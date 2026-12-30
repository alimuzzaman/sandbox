"""Unit tests for remote VPS hosting (specs/014-remote-vps-hosting/).

Stdlib `unittest` only, no docker, no real SSH/VPS -- pure config-read/write,
SSH/git command-construction, and deploy-mechanism logic. Run from the repo root:

    .cli-venv/bin/python -m unittest discover -s tests -v

Per Constitution Principle IV, this unit coverage is NOT proof of done on its
own -- see specs/014-remote-vps-hosting/quickstart.md for the required
live-verification pass against a real VPS.
"""
import json
import importlib.util
import io
import os
import shlex
import subprocess
from tests.subprocess_support import python_script, run_test_process, synthetic_environment
import sys
import tarfile
import tempfile
import types
import unittest
import urllib.error
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import ANY, call, patch, MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sandbox.core._remote as sr  # noqa: E402
import sandbox.core._config as _cfgmod  # noqa: E402
import sandbox.commands.remote as remote_cmd  # noqa: E402
import sandbox.commands.deploy as deploy_cmd  # noqa: E402
import sandbox.commands.integ as integ_cmd  # noqa: E402


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                        stdout=stdout, stderr=stderr)


def _staged_source(revision="f" * 40):
    digest = "sha256:" + "a" * 64
    receipt = json.dumps({"schema_version": 1, "source_revision": revision,
                          "runtime_revision": sr._remote_mcp_runtime_revision(),
                          "archive_digest": digest}, sort_keys=True, separators=(",", ":"))
    return {"stage_name": f".sb-src-stage-{revision[:12]}-" + "1" * 32,
            "source_revision": revision,
            "runtime_revision": sr._remote_mcp_runtime_revision(),
            "archive_digest": digest, "receipt": receipt}


class _patched_config_local:
    """sandbox/core/__init__.py back-fills CONFIG_LOCAL into every submodule's
    OWN namespace (see its module docstring) -- _remote.py's write path and
    _config.py's _local_yaml() read path each resolve their OWN separate
    binding, even though both started out pointing at the same object. A
    single patch.object on just one module leaves the other reading/writing
    the REAL sandbox.local.yml. Patch both together so reads and writes in a
    test agree on the same temp path. RUNTIME_DIR moves beside it too, so the
    remote-registration lock is per-test instead of the machine's real lock,
    which a running Sandbox process may hold."""
    def __init__(self, path):
        self._patches = [
            patch.object(sr, "CONFIG_LOCAL", path),
            patch.object(_cfgmod, "CONFIG_LOCAL", path),
            patch.object(sr, "RUNTIME_DIR", Path(path).parent / "runtime"),
        ]

    def __enter__(self):
        for p in self._patches:
            p.__enter__()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.__exit__(*exc)


class TestCmdEdgeRegression(unittest.TestCase):
    def test_f7_cmd_edge_status_output_json_and_text(self):
        fake_entry = {"name": "myvps", "ssh": "user@host", "front_door": "nginx"}
        fake_report = {
            "nginx_active": True,
            "config_valid": True,
            "nginx_version": "1.25.1",
            "unloaded_routes": [],
            "conflicts": [],
            "certificate_problems": [],
            "routes": [
                {
                    "file": "/etc/nginx/conf.d/sandbox-coverage-asb.bd.conf",
                    "loaded": True,
                    "hostnames": ["*.asb.bd"],
                    "coverage_fallback": True,
                    "certificates": [],
                }
            ],
        }

        args = types.SimpleNamespace(name="myvps", remove_route=None, confirm=False)
        with patch.object(sr, "get_remote", return_value=fake_entry), \
             patch("sandbox.hosting.front_door.front_door_mode", return_value="nginx"), \
             patch("sandbox.hosting.front_door.nginx.status", return_value=fake_report):

            # 1. JSON output
            buf_json = StringIO()
            with redirect_stdout(buf_json):
                remote_cmd._cmd_edge(args, as_json=True)
            out_json = buf_json.getvalue().strip()
            self.assertTrue(out_json, "Expected JSON output from _cmd_edge, got empty string")
            data = json.loads(out_json)
            self.assertTrue(data.get("ok"))
            self.assertEqual(data.get("name"), "myvps")
            self.assertTrue(data["routes"][0].get("coverage_fallback"))

            # 2. Text output
            buf_text = StringIO()
            with redirect_stdout(buf_text):
                remote_cmd._cmd_edge(args, as_json=False)
            out_text = buf_text.getvalue().strip()
            self.assertTrue(out_text, "Expected text output from _cmd_edge, got empty string")
            self.assertIn("myvps: front door nginx 1.25.1", out_text)
            self.assertIn("(coverage fallback)", out_text)


class TestRemoteBlockConfig(unittest.TestCase):
    def test_round_trip_preserves_unrelated_config(self):
        with tempfile.TemporaryDirectory() as d:
            local_yml = Path(d) / "sandbox.local.yml"
            local_yml.write_text("licensing:\n  elementor_pro_key: keep-me\n")
            with _patched_config_local(local_yml):
                sr._write_remote_block({"myvps": {"ssh": "ubuntu@1.2.3.4"}})
                block = sr._remote_block()
                self.assertEqual(block, {"myvps": {"ssh": "ubuntu@1.2.3.4"}})
                # unrelated section untouched
                import yaml
                raw = yaml.safe_load(local_yml.read_text())
                self.assertEqual(raw["licensing"]["elementor_pro_key"], "keep-me")

    def test_empty_block_removes_the_key_entirely(self):
        with tempfile.TemporaryDirectory() as d:
            local_yml = Path(d) / "sandbox.local.yml"
            with _patched_config_local(local_yml):
                sr._write_remote_block({"myvps": {"ssh": "x"}})
                sr._write_remote_block({})
                import yaml
                raw = yaml.safe_load(local_yml.read_text()) or {}
                self.assertNotIn("remotes", raw)

    def test_put_remote_is_idempotent_on_reregister(self):
        with tempfile.TemporaryDirectory() as d:
            local_yml = Path(d) / "sandbox.local.yml"
            with _patched_config_local(local_yml):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=False)
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=False)
                self.assertEqual(len(sr.list_remotes()), 1)
                self.assertEqual(sr.get_remote("myvps")["ssh"], "ubuntu@1.2.3.4")

    def test_put_remote_updates_only_given_fields(self):
        with tempfile.TemporaryDirectory() as d:
            local_yml = Path(d) / "sandbox.local.yml"
            with _patched_config_local(local_yml):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=False)
                sr.put_remote("myvps", provisioned=True)
                entry = sr.get_remote("myvps")
                self.assertEqual(entry["ssh"], "ubuntu@1.2.3.4")
                self.assertTrue(entry["provisioned"])

    def test_remove_remote_is_local_only(self):
        with tempfile.TemporaryDirectory() as d:
            local_yml = Path(d) / "sandbox.local.yml"
            with _patched_config_local(local_yml):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                existed = sr.remove_remote("myvps")
                self.assertTrue(existed)
                self.assertIsNone(sr.get_remote("myvps"))
                # removing again is a no-op, not an error
                self.assertFalse(sr.remove_remote("myvps"))


class TestFeature022FinalRemoteRegression(unittest.TestCase):
    def test_machine_scoped_list_keeps_exact_json_envelope_without_secret_fields(self):
        remotes = {
            "zeta": {"ssh": "user@private.example", "provisioned": True},
            "alpha": {"ssh": "user@other.example", "provisioned": False},
        }
        output = StringIO()
        with patch.object(sr, "list_remotes", return_value=remotes), \
             patch.object(sr, "check_reachable_diagnostic", side_effect=(
                 {"reachable": True, "state": "reachable", "latency_ms": 10},
                 {"reachable": False, "state": "timeout", "latency_ms": 20_000},
             )), \
             redirect_stdout(output):
            remote_cmd._cmd_list(types.SimpleNamespace(), True)

        payload = json.loads(output.getvalue())
        self.assertEqual(payload, {
            "ok": True,
            "remotes": [
                {"name": "alpha", "ssh_configured": True, "reachable": True,
                 "reachability": {"state": "reachable", "latency_ms": 10},
                 "provisioned": False, "provider": "unknown", "storage_floor_gb": 0},
                {"name": "zeta", "ssh_configured": True, "reachable": False,
                 "reachability": {"state": "timeout", "latency_ms": 20_000},
                 "provisioned": True, "provider": "unknown", "storage_floor_gb": 0},
            ],
            "error": None,
        })
        self.assertNotIn("private.example", output.getvalue())
        self.assertNotIn("other.example", output.getvalue())

    def test_machine_scoped_list_exposes_only_safe_provider_labels(self):
        remotes = {
            "safe": {"ssh": "user@safe.example", "provider": "hetzner"},
            "missing": {"ssh": "user@missing.example"},
            "blank": {"ssh": "user@blank.example", "provider": " \t "},
            "nonstring": {"ssh": "user@number.example", "provider": 42},
            "uppercase": {"ssh": "user@uppercase.example", "provider": "DigitalOcean"},
            "space": {"ssh": "user@space.example", "provider": "digital ocean"},
            "control": {"ssh": "user@control.example", "provider": "trusted\nprovider"},
            "secret": {"ssh": "user@secret.example", "provider": "vultr",
                       "bearer_token": "remote-list-secret"},
        }
        output = StringIO()
        with patch.object(sr, "list_remotes", return_value=remotes), \
             patch.object(sr, "check_reachable_diagnostic", return_value={
                 "reachable": False, "state": "unreachable", "latency_ms": 1,
             }), \
             redirect_stdout(output):
            remote_cmd._cmd_list(types.SimpleNamespace(), True)

        payload = json.loads(output.getvalue())
        providers = {row["name"]: row.get("provider") for row in payload["remotes"]}
        self.assertEqual(providers, {
            "blank": "unknown",
            "control": "unknown",
            "missing": "unknown",
            "nonstring": "unknown",
            "safe": "hetzner",
            "secret": "vultr",
            "space": "unknown",
            "uppercase": "unknown",
        })
        for value in ("safe.example", "missing.example", "blank.example", "number.example",
                      "uppercase.example", "space.example", "control.example", "secret.example",
                      "remote-list-secret"):
            self.assertNotIn(value, output.getvalue())

    def test_machine_scoped_list_human_output_includes_provider_without_secrets(self):
        remotes = {
            "myvps": {"ssh": "user@private.example", "provider": "digitalocean",
                      "bearer_token": "remote-list-secret"},
        }
        output = StringIO()
        with patch.object(sr, "list_remotes", return_value=remotes), \
             patch.object(sr, "check_reachable_diagnostic", return_value={
                 "reachable": True, "state": "reachable", "latency_ms": 1,
             }), \
             redirect_stdout(output):
            remote_cmd._cmd_list(types.SimpleNamespace(), False)

        self.assertIn("digitalocean", output.getvalue())
        self.assertNotIn("private.example", output.getvalue())
        self.assertNotIn("remote-list-secret", output.getvalue())


class TestRemoteListProjectSelection(unittest.TestCase):
    """5bda94d7: --project-dir keeps listing every remote and marks the selected one."""

    REMOTES = {
        "alpha": {"ssh": "user@alpha.example", "provisioned": True},
        "beta": {"ssh": "user@beta.example", "provisioned": True},
    }

    def _run(self, descriptor, as_json=True, project_dir="/tmp/proj"):
        output = StringIO()
        with patch.object(sr, "list_remotes", return_value=self.REMOTES), \
             patch.object(sr, "check_reachable_diagnostic", return_value={
                 "reachable": True, "state": "reachable", "latency_ms": 1}), \
             patch("sandbox.application.context.load_project_descriptor",
                   return_value=descriptor), \
             redirect_stdout(output):
            remote_cmd._cmd_list(types.SimpleNamespace(project_dir=project_dir), as_json)
        return output.getvalue()

    def test_project_selected_remote_is_marked_and_all_remotes_listed(self):
        payload = json.loads(self._run({"runtime": {"default": "remote", "remote": "beta"}}))
        self.assertEqual([r["name"] for r in payload["remotes"]], ["alpha", "beta"])
        self.assertEqual({r["name"]: r["selected"] for r in payload["remotes"]},
                         {"alpha": False, "beta": True})
        self.assertEqual(payload["selection"],
                         {"remote": "beta", "source": "project-default", "registered": True})

    def test_project_without_runtime_remote_selects_nothing(self):
        payload = json.loads(self._run({}))
        self.assertTrue(all(r["selected"] is False for r in payload["remotes"]))
        self.assertEqual(payload["selection"]["source"], "none")

    def test_unregistered_project_remote_is_reported(self):
        payload = json.loads(self._run({"runtime": {"remote": "gamma"}}))
        self.assertEqual(payload["selection"],
                         {"remote": "gamma", "source": "project", "registered": False})

    def test_human_output_marks_selected_remote(self):
        text = self._run({"runtime": {"default": "remote", "remote": "alpha"}}, as_json=False)
        self.assertIn("* alpha", text)
        self.assertIn("[selected by project]", text)
        self.assertIn("  beta", text)
        self.assertNotIn("alpha.example", text)

    def test_without_project_dir_rows_have_no_selected_key(self):
        output = StringIO()
        with patch.object(sr, "list_remotes", return_value=self.REMOTES), \
             patch.object(sr, "check_reachable_diagnostic", return_value={
                 "reachable": True, "state": "reachable", "latency_ms": 1}), \
             redirect_stdout(output):
            remote_cmd._cmd_list(types.SimpleNamespace(), True)
        payload = json.loads(output.getvalue())
        self.assertNotIn("selection", payload)
        self.assertTrue(all("selected" not in r for r in payload["remotes"]))

    def test_parser_accepts_project_dir_for_remote_list(self):
        from sandbox import cli
        seen = {}

        def capture(args, as_json):
            seen["project_dir"] = getattr(args, "project_dir", None)

        with patch.object(sys, "argv", ["sb", "remote", "list", "--project-dir", "."]), \
             patch.object(cli, "write_compose_files") as compose, \
             patch.object(remote_cmd, "_cmd_list", capture):
            try:
                cli.main()
            except SystemExit as exc:
                self.assertIn(exc.code, (0, None))
        compose.assert_called_once()
        self.assertEqual(seen.get("project_dir"), ".")


class TestValidateRemoteName(unittest.TestCase):
    def test_valid_names_pass(self):
        for name in ["myvps", "my-vps", "my_vps", "vps1"]:
            self.assertEqual(sr.validate_remote_name(name), name)

    def test_invalid_names_raise(self):
        for name in ["My VPS", "vps!", "", "  ", "VPS"]:
            with self.assertRaises(ValueError):
                sr.validate_remote_name(name)


class TestSshRun(unittest.TestCase):
    def test_raises_when_no_ssh_configured(self):
        with self.assertRaises(ValueError):
            sr.ssh_run({}, "true")

    def test_bounded_ssh_uses_concurrent_capped_runner(self):
        expected = object()
        runner = MagicMock()
        runner.run.return_value = expected
        with patch.object(sr, "_ensure_ssh_control_dir"), \
                patch.object(sr, "ssh_command_args",
                             return_value=["ssh", "fixture", "command"]), \
                patch("sandbox.services.process.BoundedProcessRunner",
                      return_value=runner) as runner_type:
            observed = sr.ssh_run_bounded(
                {"ssh": "fixture"}, "command", timeout=900,
                max_output=65536, terminate_on_output_limit=True,
            )

        self.assertIs(observed, expected)
        runner_type.assert_called_once_with(
            max_output=65536, terminate_on_output_limit=True,
        )
        runner.run.assert_called_once_with(
            ("ssh", "fixture", "command"), timeout=900,
        )

    def test_ssh_stream_forwards_lines_and_returns_bounded_text_tail(self):
        real_popen = subprocess.Popen
        lines = []

        def local_process(*_args, **_kwargs):
            return real_popen(
                ["sh", "-c", "printf 'first\\nsecond\\n'"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, bufsize=0,
            )

        with patch.object(sr.subprocess, "Popen", side_effect=local_process):
            result = sr.ssh_stream(
                {"ssh": "ubuntu@1.2.3.4"}, "ignored", timeout=10,
                on_line=lines.append,
            )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "first\nsecond\n")
        self.assertEqual(lines, ["first", "second"])

    @patch("subprocess.run")
    def test_builds_expected_ssh_command(self, mock_run):
        mock_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                    patch.object(sr, "_ensure_ssh_control_dir"), \
                    patch.object(sr, "_ssh_control_dir", return_value=Path('/fixture/s')):
                sr.ssh_run({"ssh": "ubuntu@1.2.3.4"}, "true", timeout=10)
                args = mock_run.call_args[0][0]
                self.assertEqual(args[0], "ssh")
                self.assertIn("ubuntu@1.2.3.4", args)
                self.assertIn("true", args)
                self.assertIn("ControlMaster=auto", args)
                self.assertIn("ControlPersist=600", args)
                self.assertIn("ServerAliveInterval=30", args)
                self.assertIn("ServerAliveCountMax=3", args)
                control_path = next(arg for arg in args if arg.startswith("ControlPath="))
                self.assertIn("%C", control_path)
                self.assertNotIn("ubuntu", control_path)
                self.assertNotIn("1.2.3.4", control_path)

    def test_control_directory_is_owner_only(self):
        with tempfile.TemporaryDirectory() as runtime:
            control_dir = Path(runtime) / "s"
            control_dir.mkdir(mode=0o755)
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                self.assertEqual(sr._ensure_ssh_control_dir(), control_dir)
            self.assertEqual(control_dir.stat().st_mode & 0o777, 0o700)

    def test_control_path_never_contains_connection_details(self):
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                    patch.object(sr, "_ensure_ssh_control_dir"), \
                    patch.object(sr, "_ssh_control_dir", return_value=Path('/fixture/s')):
                args = sr.ssh_command_args(
                    {"ssh": "deploy-token@secret-host.internal:2222"}, "true"
                )
        control_path = next(arg for arg in args if arg.startswith("ControlPath="))
        self.assertIn("%C", control_path)
        self.assertNotIn("deploy-token", control_path)
        self.assertNotIn("secret-host.internal", control_path)

    @patch("subprocess.run")
    def test_builds_expected_ssh_command_with_custom_port(self, mock_run):
        mock_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                sr.ssh_run({"ssh": "ubuntu@1.2.3.4:2222"}, "true", timeout=10)
                args = mock_run.call_args[0][0]
                self.assertIn("-p", args)
                self.assertIn("2222", args)
                self.assertIn("ubuntu@1.2.3.4", args)

    @patch("subprocess.run")
    def test_any_ssh_or_scp_result_is_returned_without_retry(self, mock_run):
        calls = [
            ("ssh", lambda: sr.ssh_run(
                {"ssh": "ubuntu@1.2.3.4"}, "mutating-command"
            )),
            ("scp", lambda: sr.scp_run(
                {"ssh": "ubuntu@1.2.3.4"}, "local.php", "/remote/local.php"
            )),
        ]
        results = [
            (1, "remote command failed"),
            (255, "ControlPath too long"),
            (255, "mux_client_request_session: read from master failed"),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                for transport, call in calls:
                    for returncode, stderr in results:
                        with self.subTest(transport=transport, returncode=returncode, stderr=stderr):
                            mock_run.reset_mock()
                            mock_run.return_value = _completed(
                                returncode=returncode, stderr=stderr
                            )
                            result = call()
                            self.assertEqual(result.returncode, returncode)
                            mock_run.assert_called_once()

    @patch("subprocess.run")
    def test_ssh_timeout_is_not_replayed(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=10)
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    sr.ssh_run({"ssh": "ubuntu@1.2.3.4"}, "true", timeout=10)
        mock_run.assert_called_once()

    @patch("subprocess.run")
    def test_scp_uses_control_options_with_custom_port(self, mock_run):
        mock_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                    patch.object(sr, "_ensure_ssh_control_dir"), \
                    patch.object(sr, "_ssh_control_dir", return_value=Path('/fixture/s')):
                result = sr.scp_run(
                    {"ssh": "ubuntu@1.2.3.4:2222"}, "local.php", "/remote/local.php"
                )
        self.assertEqual(result.returncode, 0)
        multiplexed_args = mock_run.call_args[0][0]
        self.assertIn("ControlMaster=auto", multiplexed_args)
        self.assertIn("ControlPersist=600", multiplexed_args)
        self.assertIn("-P", multiplexed_args)
        self.assertIn("2222", multiplexed_args)
        control_path = next(arg for arg in multiplexed_args if arg.startswith("ControlPath="))
        self.assertIn("%C", control_path)
        self.assertNotIn("ubuntu", control_path)

    @patch("subprocess.run")
    @patch("sandbox.core._remote._ensure_ssh_control_dir", side_effect=PermissionError("denied"))
    def test_ssh_uses_direct_mode_when_control_directory_preparation_fails(
            self, mock_ensure, mock_run):
        mock_run.return_value = _completed(returncode=0)
        sr.ssh_run({"ssh": "ubuntu@1.2.3.4"}, "true")
        mock_ensure.assert_called_once()
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        self.assertIn("BatchMode=yes", args)
        self.assertIn("ConnectTimeout=10", args)
        self.assertNotIn("ControlMaster=auto", args)
        self.assertNotIn("ControlPersist=600", args)

    @patch("subprocess.run")
    @patch("sandbox.core._remote._ensure_ssh_control_dir", side_effect=OSError("readonly"))
    def test_scp_uses_direct_mode_when_control_directory_preparation_fails(
            self, mock_ensure, mock_run):
        mock_run.return_value = _completed(returncode=0)
        sr.scp_run({"ssh": "ubuntu@1.2.3.4:2222"}, "local.php", "/remote/local.php")
        mock_ensure.assert_called_once()
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        self.assertIn("-P", args)
        self.assertIn("2222", args)
        self.assertNotIn("ControlMaster=auto", args)
        self.assertNotIn("ControlPersist=60", args)

    def test_parses_ssh_url_with_custom_port(self):
        parts = sr.remote_ssh_parts("ssh://ubuntu@1.2.3.4:2222")
        self.assertEqual(parts["target"], "ubuntu@1.2.3.4")
        self.assertEqual(parts["host"], "1.2.3.4")
        self.assertEqual(parts["port"], 2222)

    def test_redacts_ssh_target_from_user_visible_error(self):
        error = sr.redact_ssh_connection(
            "ssh://ubuntu@1.2.3.4:2222: connection refused",
            {"ssh": "ubuntu@1.2.3.4:2222"},
        )
        self.assertNotIn("ubuntu@1.2.3.4", error)
        self.assertIn("[redacted SSH target]", error)

    def test_ssh_process_without_input_does_not_read_caller_stdin(self):
        saved_stdin = os.dup(0)

        def _restore_stdin():
            os.dup2(saved_stdin, 0)
            os.close(saved_stdin)

        self.addCleanup(_restore_stdin)
        r_fd, w_fd = os.pipe()
        try:
            os.write(w_fd, b"line-1\nline-2\n")
        finally:
            os.close(w_fd)
        os.dup2(r_fd, 0)
        os.close(r_fd)

        cmd = [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"]
        with patch.object(sr, "ssh_command_args", return_value=cmd):
            result = sr.ssh_process({"ssh": "u@h"}, "true", timeout=10)

        self.assertEqual(result.stdout.strip(), "0")
        self.assertEqual(os.read(0, 100), b"line-1\nline-2\n")

    def test_ssh_process_with_input_still_sends_it(self):
        cmd = [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"]
        with patch.object(sr, "ssh_command_args", return_value=cmd):
            result = sr.ssh_process({"ssh": "u@h"}, "true", input_data="abc", timeout=10)

        self.assertEqual(result.stdout.strip(), "3")


class TestSafeRemoteDiagnostics(unittest.TestCase):
    def test_redacts_both_openssh_host_port_messages(self):
        remote = {"ssh": "deployop@vps.example.net:2222"}
        lines = [
            "ssh: connect to host 203.0.113.9 port 2222: Connection refused",
            "Warning: Permanently added '[vps.example.net]:2222' (ED25519) to known hosts.",
        ]
        for line in lines:
            for value in (line, line.encode()):
                with self.subTest(line=line, kind=type(value).__name__):
                    result = sr._safe_remote_diagnostic(
                        types.SimpleNamespace(stderr=value), remote, limit=350)
                    for private in ("203.0.113.9", "vps.example.net", "2222", "deployop"):
                        self.assertNotIn(private, result)
                    self.assertIn("[redacted SSH target]", result)

    def test_redacts_plain_bracketed_and_paired_targets_and_user(self):
        for ssh, host in [("deployop@vps.example.net:2222", "vps.example.net"),
                          ("ssh://deployop@[2001:db8::9]:2222", "2001:db8::9")]:
            text = f"{host} [{host}] {host}:2222 [{host}]:2222 user deployop port 2222"
            result = sr.redact_ssh_connection(text, {"ssh": ssh})
            for private in (host, "2222", "deployop"):
                self.assertNotIn(private, result)

    def test_redacts_remote_home_paths_and_user_without_network_resolution(self):
        for path in ("/home/deployop/sandbox/runtime/storage/reservations.json",
                     "/srv/private-custom-home/runtime/storage/reservations.json"):
            with self.subTest(path=path), patch.object(sr, "ssh_run") as ssh:
                result = sr.redact_ssh_connection(
                    f"PermissionError: '{path}' user deployop", {"ssh": "deployop@vps.example.net"})
                ssh.assert_not_called()
                self.assertNotIn(path, result)
                self.assertNotIn("deployop", result)
                self.assertIn("PermissionError", result)
                self.assertIn("[redacted remote path]", result)

    def test_identity_masks_cannot_erase_credential_assignment_prefixes(self):
        result = sr._safe_remote_diagnostic(types.SimpleNamespace(
            stderr="token=opaque-private-one password=opaque-private-two\nValueError: failed"),
            {"ssh": "token@password:2222"}, limit=350)
        self.assertNotIn("opaque-private-one", result)
        self.assertNotIn("opaque-private-two", result)
        self.assertIn("ValueError: failed", result)

    def test_diagnostic_never_falls_back_to_stdout(self):
        for stderr in ("", "   ", b"", b" "):
            result = sr._safe_remote_diagnostic(types.SimpleNamespace(
                stderr=stderr, stdout='{"machine_identity":"private-stdout-value"}'))
            self.assertEqual(result, "")

    def test_stderr_is_bounded_before_decode_and_redaction(self):
        class DecodeGuard(bytes):
            def strip(self, *args):
                return type(self)(super().strip(*args))

            def decode(self, *args, **kwargs):
                if len(self) > 16 * 1024:
                    raise AssertionError("decoded oversized stderr before bounding")
                return super().decode(*args, **kwargs)

        text = "x" * 32000 + "\nValueError: unsafe reservation ledger"
        for value in (text, DecodeGuard(text.encode())):
            with self.subTest(kind=type(value).__name__), \
                 patch.object(sr, "redact_ssh_connection", wraps=sr.redact_ssh_connection) as redact:
                result = sr._safe_remote_diagnostic(types.SimpleNamespace(stderr=value), limit=350)
                self.assertIn("unsafe reservation ledger", result)
                self.assertLessEqual(len(redact.call_args.args[0]), 16 * 1024)

    def test_cut_credential_line_is_dropped_and_single_oversized_line_is_suppressed(self):
        secret = "Z" * 20000
        for suffix in ("", "\nValueError: unsafe reservation ledger"):
            for value in ("Authorization: Bearer " + secret + suffix,
                          ("Authorization: Bearer " + secret + suffix).encode()):
                result = sr._safe_remote_diagnostic(types.SimpleNamespace(stderr=value), limit=350)
                self.assertNotIn("ZZZZ", result)
                if suffix:
                    self.assertEqual(result, suffix.strip())
                else:
                    self.assertEqual(result, "")

    def test_display_truncation_happens_after_redaction(self):
        secret = "synthetic-private-value" * 20
        result = sr._safe_remote_diagnostic(types.SimpleNamespace(
            stderr="Authorization: Bearer " + secret + "\nValueError: failed"), limit=80)
        self.assertNotIn("synthetic", result)
        self.assertIn("[REDACTED]", result)
        self.assertIn("ValueError: failed", result)
        self.assertLessEqual(len(result), 80)


class TestRemoteDiagnostics(unittest.TestCase):
    @patch("sandbox.core._remote._control_primary_open")
    def test_resource_and_inventory_use_authenticated_control_http(self, urlopen):
        response = MagicMock(status=200)
        response.read.side_effect = [
            b'{"resource_schema":1,"result":{"identity":"host-a"}}',
            b'{"ok":true,"inventory_schema":1,"transport":"control"}',
            b'{"ok":true,"inventory_schema":1,"transport":"control"}',
        ]
        urlopen.return_value.__enter__.return_value = response
        remote = {"control_url": "https://control.example.test",
                  "bearer_token": "secret-token"}
        result = sr.remote_resource_request(remote, {"action": "observe"}, timeout=10)
        self.assertEqual(result["result"]["identity"], "host-a")
        request = urlopen.call_args_list[0].args[0]
        self.assertEqual(request.full_url, "https://control.example.test/resources")
        self.assertEqual(request.method, "POST")
        self.assertEqual(json.loads(request.data), {"action": "observe"})
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
        inventory = sr.remote_inventory(remote)
        self.assertEqual(inventory["inventory_schema"], 1)
        self.assertEqual(urlopen.call_args_list[1].args[0].full_url,
                         "https://control.example.test/inventory")
        sr.remote_inventory(remote, mode="deep")
        self.assertEqual(urlopen.call_args_list[2].args[0].full_url,
                         "https://control.example.test/inventory?deep=1")
        self.assertEqual(urlopen.call_args_list[2].args[1], 210)

    @patch("sandbox.core._remote._control_primary_open")
    def test_diagnostics_use_authenticated_https_without_ssh(self, urlopen):
        response = MagicMock(status=200)
        response.read.return_value = b'{"ok":true,"memory_available_mb":1024}'
        urlopen.return_value.__enter__.return_value = response
        result = sr.remote_diagnostics({
            "control_url": "https://control.example.test", "bearer_token": "secret-token",
        })
        self.assertEqual(result["memory_available_mb"], 1024)
        request = urlopen.call_args[0][0]
        self.assertEqual(request.full_url, "https://control.example.test/diagnostics")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")

    @patch("sandbox.core._remote._control_primary_open")
    def test_process_diagnostics_require_versioned_control_capability(self, urlopen):
        response = MagicMock(status=200)
        response.read.return_value = json.dumps({
            "ok": True,
            "diagnostics_schema": 2,
            "transport": "control",
            "capabilities": ["process_view", "container_view"],
            "process_view": {"status": "complete"},
            "containers": {"status": "unavailable"},
        }).encode()
        urlopen.return_value.__enter__.return_value = response
        result = sr.remote_diagnostics({
            "control_url": "https://control.example.test", "bearer_token": "secret-token",
        }, include_processes=True)
        self.assertEqual(result["diagnostics_schema"], 2)
        request = urlopen.call_args[0][0]
        self.assertEqual(
            request.full_url, "https://control.example.test/diagnostics?processes=1"
        )

    @patch("sandbox.core._remote._control_primary_open")
    def test_process_diagnostics_reject_old_service_without_capability(self, urlopen):
        response = MagicMock(status=200)
        response.read.return_value = b'{"ok":true,"memory_available_mb":1024}'
        urlopen.return_value.__enter__.return_value = response
        with self.assertRaisesRegex(RuntimeError, "does not support process diagnostics"):
            sr.remote_diagnostics({
                "control_url": "https://control.example.test", "bearer_token": "secret-token",
            }, include_processes=True)

    @patch("sandbox.core._remote._control_primary_open")
    def test_diagnostics_allow_only_matching_registered_tailscale_http(self, urlopen):
        response = MagicMock(status=200)
        response.read.return_value = b'{"ok":true}'
        urlopen.return_value.__enter__.return_value = response
        result = sr.remote_diagnostics({
            "control_url": "http://100.64.1.2:9174",
            "control_transport": "tailscale",
            "tailscale_host": "100.64.1.2",
            "bearer_token": "secret-token",
        })
        self.assertTrue(result["ok"])
        with self.assertRaisesRegex(RuntimeError, "HTTPS"):
            sr.remote_diagnostics({
                "control_url": "http://100.64.1.3:9174",
                "control_transport": "tailscale",
                "tailscale_host": "100.64.1.2",
                "bearer_token": "secret-token",
            })

    def test_ssh_process_probe_keeps_the_biggest_processes(self):
        """sb feedback a5f4c657: ps lists by PID, and only the first rows are kept."""
        with tempfile.TemporaryDirectory() as directory:
            fakes = {"ps": "i=1; while [ $i -le 300 ]; do echo \"  $i 1 0.0 0.0 $i small\"; i=$((i+1)); done\n"
                           "echo '  999 1 0.1 40.0 9000000 biggest'\n",
                     "docker": "exit 1\n"}
            for name, body in fakes.items():
                path = Path(directory) / name
                path.write_text("#!/bin/sh\n" + body)
                path.chmod(0o755)
            probe = subprocess.run(["sh", "-c", sr._SSH_PROCESS_COMMAND], text=True,
                                   capture_output=True, timeout=30,
                                   env={"PATH": f"{directory}:/usr/bin:/bin"})
        view, _containers = sr._parse_ssh_process_view(probe.stdout)
        pids = {row["pid"] for row in view["processes"]}
        self.assertEqual(len(pids), 100)
        self.assertIn(999, pids)
        self.assertNotIn(1, pids)

    def test_diagnostics_require_https_control_and_token(self):
        with self.assertRaisesRegex(RuntimeError, "HTTPS"):
            sr.remote_diagnostics({"control_url": "http://control.example.test", "bearer_token": "x"})
        with self.assertRaisesRegex(RuntimeError, "bearer token"):
            sr.remote_diagnostics({"control_url": "https://control.example.test"})

    def test_ssh_diagnostics_are_disabled_before_any_probe(self):
        with self.assertRaisesRegex(RuntimeError, "no longer supported"):
            sr.remote_ssh_diagnostics({"ssh": "registered-target"})

    def test_process_view_is_bounded_grouped_and_privacy_safe(self):
        process = "\n".join((
            "__SANDBOX_PS_BEGIN__",
            "20 1 1.5 2.0 100 worker",
            "10 1 3.0 2.0 200 /private/token",
            "30 1 2.0 2.0 300 worker",
            "__SANDBOX_PS_END__",
            "__SANDBOX_DOCKER_BEGIN__",
            "__SANDBOX_DOCKER_AVAILABLE__",
            '{"Name":"web","CPUPerc":"4.5%","MemUsage":"2MiB / 4MiB","MemPerc":"50%","PIDs":"3"}',
            "__SANDBOX_DOCKER_END__",
        ))
        process_view, containers = sr._parse_ssh_process_view(process)
        self.assertEqual(process_view["status"], "complete")
        self.assertEqual(process_view["apps"][0]["name"], "worker")
        self.assertEqual(process_view["apps"][0]["process_count"], 2)
        self.assertEqual(process_view["processes"][0]["name"], "redacted")
        self.assertEqual(containers["rows"][0]["memory_used_bytes"], 2 * 1024 * 1024)

    def test_process_parser_marks_bounds_and_optional_docker_fallback(self):
        rows = [f"{pid} 1 0.1 0.1 1 worker" for pid in range(1, 102)]
        payload = "\n".join([
            "__SANDBOX_PS_BEGIN__", *rows, "__SANDBOX_PS_END__",
            "__SANDBOX_DOCKER_BEGIN__", "__SANDBOX_DOCKER_END__",
        ])
        process_view, containers = sr._parse_ssh_process_view(payload)
        self.assertEqual(process_view["status"], "partial")
        self.assertEqual(process_view["observed_count"], 101)
        self.assertTrue(process_view["truncated"])
        self.assertEqual(len(process_view["processes"]), 100)
        self.assertEqual(containers["status"], "unavailable")

        invalid = payload.replace("1 1 0.1 0.1 1 worker", "1 1 nan 0.1 1 worker", 1)
        invalid_view, _ = sr._parse_ssh_process_view(invalid)
        self.assertEqual(invalid_view["status"], "partial")

    def test_empty_ps_section_is_unavailable_not_an_empty_complete_host(self):
        process_view, _ = sr._parse_ssh_process_view(
            "__SANDBOX_PS_BEGIN__\n__SANDBOX_PS_END__\n"
            "__SANDBOX_DOCKER_BEGIN__\n__SANDBOX_DOCKER_END__\n"
        )
        self.assertEqual(process_view["status"], "unavailable")

    @patch("sandbox.core._remote._control_primary_open")
    def test_verify_remote_returns_safe_authenticated_envelope(self, urlopen):
        response = MagicMock(status=400)
        response.__enter__.return_value = response
        urlopen.return_value = response
        token = "super-secret-token"
        result = sr.verify_remote({
            "control_url": "https://control.example.test",
            "bearer_token": token,
            "mcp_service": {"runtime_revision": "abc123"},
        }, name="myvps")
        self.assertTrue(result["authenticated"])
        self.assertEqual(result["endpoint"], {"scheme": "https", "host": "control.example.test"})
        self.assertEqual(result["revision"], "abc123")
        self.assertNotIn(token, json.dumps(result))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), f"Bearer {token}")

    @patch("sandbox.core._remote._control_primary_open")
    def test_verify_remote_redacts_auth_failure_and_userinfo(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            "https://control.example.test/mcp", 401, "Unauthorized", {}, None,
        )
        result = sr.verify_remote({
            "control_url": "https://control.example.test",
            "bearer_token": "secret-token",
        })
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "remote_auth_failed")
        with self.assertRaisesRegex(RuntimeError, "auth_verification_unavailable"):
            sr.verify_remote({
                "control_url": "https://user:password@control.example.test",
                "bearer_token": "secret-token",
            })


class TestCheckReachable(unittest.TestCase):
    @patch("subprocess.run")
    def test_true_on_zero_exit(self, mock_run):
        mock_run.return_value = _completed(returncode=0)
        self.assertTrue(sr.check_reachable({"ssh": "ubuntu@1.2.3.4"}))
        mock_run.assert_called_once_with(
            [
                "ssh",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=15",
                "-o", "ConnectionAttempts=1",
                "-o", "ControlMaster=no",
                "ubuntu@1.2.3.4",
                "true",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    @patch("subprocess.run")
    def test_custom_port_keeps_probe_single_and_non_multiplexed(self, mock_run):
        mock_run.return_value = _completed(returncode=0)
        self.assertTrue(sr.check_reachable({"ssh": "ubuntu@1.2.3.4:2222"}))
        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[-2:], ["ubuntu@1.2.3.4", "true"])
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        self.assertIn("ControlMaster=no", argv)
        self.assertNotIn("ControlPath", " ".join(argv))
        self.assertEqual(mock_run.call_count, 1)

    @patch("subprocess.run")
    def test_false_on_nonzero_exit(self, mock_run):
        mock_run.return_value = _completed(returncode=255, stderr="Connection refused")
        self.assertFalse(sr.check_reachable({"ssh": "ubuntu@1.2.3.4"}))

    @patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=20))
    def test_false_on_timeout(self, mock_run):
        self.assertFalse(sr.check_reachable({"ssh": "ubuntu@1.2.3.4"}))

    @patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=20))
    def test_diagnostic_distinguishes_timeout_without_target_or_output(self, mock_run):
        self.assertEqual(
            sr.check_reachable_diagnostic({"ssh": "ubuntu@1.2.3.4"}),
            {"reachable": False, "state": "timeout", "latency_ms": 20_000},
        )
        mock_run.assert_called_once()

    @patch("subprocess.run", side_effect=OSError("ssh unavailable"))
    def test_false_on_ssh_os_error(self, mock_run):
        self.assertFalse(sr.check_reachable({"ssh": "ubuntu@1.2.3.4"}))
        self.assertEqual(mock_run.call_count, 1)

    def test_false_on_missing_ssh_config(self):
        self.assertFalse(sr.check_reachable({}))

    def test_classify_ssh_failure(self):
        cases = (
            ("Permission denied (publickey).", "authentication_failed"),
            ("Host key authentication failed.", "authentication_failed"),
            ("ssh: Could not resolve hostname host.example: nodename nor servname provided", "dns_failed"),
            ("ssh: connect to host host.example: Name or service not known", "dns_failed"),
            ("ssh: connect to host host.example port 22: Connection refused", "connection_refused"),
            ("ssh: connect to host host.example port 22: No route to host", "network_unreachable"),
            ("ssh: connect to host host.example port 22: Network is unreachable", "network_unreachable"),
            ("client_loop: send disconnect: Broken pipe", "unreachable"),
            ("", "unreachable"),
        )
        for text, expected in cases:
            with self.subTest(text=text, expected=expected):
                self.assertEqual(sr.classify_ssh_failure(text), expected)


class TestDeployTargetPath(unittest.TestCase):
    @patch("sandbox.core._remote.deploy_target_path", return_value="/srv/deploy/project")
    def test_workspace_path_matches_durable_job_slug(self, _target_path):
        path = sr.remote_workspace_path({}, "/local/path/project", "node-unit")
        self.assertTrue(path.startswith("/srv/deploy/project-workspace-"))
        self.assertNotIn(".workspace-", path)

    @patch("subprocess.run")
    def test_source_revision_scrubs_inherited_repository_git_environment(self, run):
        revision = "a" * 40
        run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            _completed(returncode=0),
            _completed(returncode=0),
        ]
        inherited = {
            "GIT_DIR": "/foreign/repository/.git",
            "GIT_WORK_TREE": "/foreign/repository",
            "GIT_INDEX_FILE": "/foreign/repository/index",
            "PRESERVE_ME": "value",
        }
        with patch.dict(os.environ, inherited, clear=True):
            resolved = sr.resolve_source_ref("/selected/source", "refs/tags/v1")

        self.assertEqual(resolved, revision)
        for call in run.call_args_list:
            environment = call.kwargs["env"]
            self.assertEqual(environment["PRESERVE_ME"], "value")
            self.assertFalse(any(key.startswith("GIT_") for key in environment))

    @patch("sandbox.core._remote.remote_workspace_path",
           return_value="/srv/sandbox/deploy-src/project-workspace-label")
    @patch("sandbox.core._remote.ssh_run", return_value=_completed())
    def test_workspace_prepare_preserves_reusable_bind_mount_directories(
            self, run, _workspace):
        path = sr.prepare_remote_workspace(
            {}, "/local/path/project", "label",
            deployed_path="/srv/sandbox/deploy-src/project")

        self.assertEqual(path, "/srv/sandbox/deploy-src/project-workspace-label")
        command = run.call_args.args[1]
        argv = shlex.split(command)
        self.assertEqual(argv[:2], ["env", "PYTHONPATH=/srv/sandbox/sb-src"])
        self.assertEqual(argv[2:6], [
            "python3", "-m", "sandbox.workspaces.checkout", "materialize",
        ])
        self.assertIn("/srv/sandbox/deploy-src/project", argv)
        self.assertIn("/srv/sandbox/deploy-src/project-workspace-label", argv)

    @patch("subprocess.run")
    def test_resolves_using_project_slug_and_remote_sandbox_home(self, mock_run):
        mock_run.return_value = _completed(returncode=0, stdout="/home/ubuntu/sandbox\n")
        path = sr.deploy_target_path({"ssh": "ubuntu@1.2.3.4"}, "/local/path/my-plugin")
        self.assertEqual(path, "/home/ubuntu/sandbox/deploy-src/my-plugin")

    @patch("subprocess.run")
    def test_generic_compose_deployment_preserves_dotted_project_name(self, mock_run):
        mock_run.return_value = _completed(returncode=0, stdout="/home/ubuntu/sandbox\n")
        core = sr._core()
        with patch.object(core, "load_project_config", return_value={"kind": "compose"}):
            path = sr.deploy_target_path(
                {"ssh": "ubuntu@1.2.3.4"}, "/local/path/alimuzzaman.me"
            )
        self.assertEqual(path, "/home/ubuntu/sandbox/deploy-src/alimuzzaman.me")

    def test_same_named_checkouts_with_deploy_slugs_get_separate_trees_and_locks(self):
        # 0e470e0e/c81d39ad: two checkouts named `hub` shared deploy-src/hub and its lock.
        import shlex
        from sandbox.core.remote_materialization import (
            RemoteMaterializationBusy, RemoteMaterializationLease)
        configs = {"/a/hub": {"kind": "wordpress", "deploySlug": "guided"},
                   "/b/hub": {"kind": "wordpress", "deploySlug": "guided-setup"},
                   "/c/hub": {"kind": "wordpress"}}
        core = sr._core()
        with patch.object(core, "load_project_config", side_effect=lambda root: configs[root]):
            paths = {root: sr.deploy_target_path({}, root, sandbox_home="/home/u/sandbox")
                     for root in configs}
        self.assertEqual(paths, {"/a/hub": "/home/u/sandbox/deploy-src/guided",
                                 "/b/hub": "/home/u/sandbox/deploy-src/guided-setup",
                                 "/c/hub": "/home/u/sandbox/deploy-src/hub"})
        held = set()

        def transport(remote, command, **kwargs):
            action, parent, name, token = shlex.split(command)[3:7]
            if (parent, name) in held:
                return _completed(returncode=73)
            held.add((parent, name))
            return _completed(stdout=json.dumps(
                {"schema_version": 1, "operation_id": token, "state": "idle", "step": 0}))
        first = RemoteMaterializationLease({}, paths["/a/hub"], transport).acquire()
        second = RemoteMaterializationLease({}, paths["/b/hub"], transport).acquire()
        self.assertNotEqual(first.name, second.name)
        with self.assertRaises(RemoteMaterializationBusy):
            RemoteMaterializationLease({}, paths["/a/hub"], transport).acquire()

    def test_compose_linked_worktree_shares_primary_deploy_binding(self):
        from sandbox.config import descriptors

        with tempfile.TemporaryDirectory() as directory:
            primary = Path(directory) / "primary.example"
            worktree = Path(directory) / "generated-worktree"
            primary.mkdir()
            worktree.mkdir()
            (primary / ".git").mkdir()
            (worktree / ".git").write_text("gitdir: /isolated/metadata\n")
            worktrees = f"worktree {primary}\0HEAD abc\0\0worktree {worktree}\0HEAD def\0\0"
            core = sr._core()
            with patch.object(descriptors, "_git_output", return_value=worktrees), \
                 patch.object(core, "load_project_config", return_value={"kind": "compose"}):
                self.assertEqual(sr.deploy_target_slug(primary), "primary.example")
                self.assertEqual(sr.deploy_target_slug(worktree), "primary.example")
            bare = f"worktree {primary}.git\0bare\0\0worktree {worktree}\0HEAD def\0\0"
            with patch.object(descriptors, "_git_output", return_value=bare), \
                 patch.object(core, "load_project_config", return_value={"kind": "compose"}):
                self.assertEqual(sr.deploy_target_slug(worktree), "primary.example")
            with patch.object(core, "load_project_config", return_value={
                    "kind": "compose", "slug": "primary.example", "deploySlug": "legacy.example"}):
                self.assertEqual(sr.deploy_target_slug(worktree), "legacy.example")

    def test_wordpress_slug_does_not_move_the_deploy_path(self):
        core = sr._core()
        with patch.object(core, "load_project_config",
                          return_value={"kind": "wordpress", "slug": "my-addon"}):
            path = sr.deploy_target_path({}, "/w/my-addon-fix-1", sandbox_home="/home/u/sandbox")
        self.assertEqual(path, "/home/u/sandbox/deploy-src/my-addon-fix-1")
        for bad in ("Hub", "../x", "a" * 64, 7):
            with self.subTest(bad=bad), patch.object(
                    core, "load_project_config", return_value={"deploySlug": bad}):
                with self.assertRaises(ValueError):
                    sr.deploy_target_slug("/w/hub")

    @patch("subprocess.run")
    def test_raises_when_sandbox_home_unresolvable(self, mock_run):
        mock_run.return_value = _completed(returncode=1, stderr="connection refused")
        with self.assertRaises(RuntimeError):
            sr.deploy_target_path({"ssh": "ubuntu@1.2.3.4"}, "/local/path/my-plugin")

    @patch("sandbox.core._remote.ssh_run")
    def test_home_resolution_timeout_is_typed_and_uses_exact_budget(self, run):
        run.side_effect = subprocess.TimeoutExpired("ssh", 901)
        with self.assertRaises(sr.RemoteHomeResolutionTimeout) as raised:
            sr.resolve_sandbox_home(
                {"ssh": "ubuntu@1.2.3.4"}, timeout=901
            )
        self.assertEqual(raised.exception.error_code,
                         "remote_home_resolution_timeout")
        run.assert_called_once_with(
            {"ssh": "ubuntu@1.2.3.4"},
            "echo ${SANDBOX_HOME:-$HOME/sandbox}", timeout=901,
        )

    @patch("sandbox.core._remote.ssh_run")
    def test_home_resolution_rejects_invalid_timeout_before_ssh(self, run):
        for value in (True, 0, 3601, 1.0, "15", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sr.resolve_sandbox_home({}, timeout=value)
        run.assert_not_called()

    @patch("sandbox.core._remote.ssh_run")
    def test_ensure_repo_does_not_mutate_after_home_preflight_timeout(self, run):
        run.side_effect = subprocess.TimeoutExpired("ssh", 600)
        with self.assertRaises(sr.RemoteHomeResolutionTimeout):
            sr.ensure_deploy_repo({}, "/local/path/project", home_timeout=600)
        self.assertEqual(run.call_count, 1)

    @patch("sandbox.core._remote.ssh_run")
    def test_untrusted_remote_home_is_rejected_before_deploy_mutation(self, run):
        malicious = "/srv/sandbox;\ntouch /tmp/remote-home-injection\n"
        run.return_value = _completed(returncode=0, stdout=malicious)
        with self.assertRaisesRegex(ValueError, "Sandbox home is invalid"):
            sr.ensure_deploy_repo({}, "/local/path/project", home_timeout=120)
        run.assert_called_once()

    @patch("sandbox.core._remote.ssh_run")
    def test_injected_sandbox_home_argument_is_validated_before_ssh(self, run):
        for value in (
            "relative/path", "/", "/srv/sandbox/", "//srv/sandbox",
            "/srv/./sandbox", "/srv/../sandbox", "/srv/sand\x00box",
            "/srv/sand\nbox", "/" + "a" * 4096, 123,
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sr.ensure_deploy_repo(
                    {}, "/local/path/project", sandbox_home=value
                )
        run.assert_not_called()

    @patch("sandbox.core._remote.ssh_run", return_value=_completed())
    def test_deploy_target_is_shell_quoted_in_every_command_position(self, run):
        home = "/srv/Sandbox Home/it's"
        target = sr.ensure_deploy_repo(
            {}, "/local/path/project", sandbox_home=home
        )
        quoted = shlex.quote(target)
        command = run.call_args.args[1]
        self.assertEqual(command.count(quoted), 2)
        self.assertIn(f"mkdir -p {quoted}", command)
        self.assertIn(f"cd {quoted}", command)


class TestPushCommits(unittest.TestCase):
    @patch("subprocess.run")
    def test_push_timeout_is_forwarded_and_bounded(self, mock_run):
        revision = "a" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            _completed(returncode=0),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                    "/home/ubuntu/sandbox/deploy-src/proj", "main",
                    push_timeout=900,
                )
        self.assertEqual(mock_run.call_args_list[1].kwargs["timeout"], 900)
        with self.assertRaisesRegex(ValueError, "1 to 3600"):
            sr.normalize_remote_push_timeout(3601)

    def test_push_timeout_rejects_int_subclasses_without_comparison(self):
        class EvilInt(int):
            def __ge__(self, other):
                raise RuntimeError("hostile comparison")

            def __le__(self, other):
                raise RuntimeError("hostile comparison")

        with self.assertRaises(ValueError):
            sr.normalize_remote_push_timeout(EvilInt(300))

    @patch("subprocess.run")
    def test_push_timeout_is_safe_and_command_free_on_expiry(self, mock_run):
        revision = "a" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            subprocess.TimeoutExpired(["git", "push", "/private/path"], 900),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                with self.assertRaises(sr.RemotePushTimeout) as raised:
                    sr.push_commits(
                        {"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                        "/home/ubuntu/sandbox/deploy-src/proj", "main",
                        push_timeout=900,
                    )
        self.assertEqual(raised.exception.timeout_seconds, 900)
        self.assertNotIn("/private/path", str(raised.exception))

    def test_nested_source_root_pushes_subtree_without_outer_files(self):
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory)
            source = outer / "site"
            source.mkdir()
            (source / "compose.yml").write_text("services: {}\n")
            (outer / "outer-secret.txt").write_text("must stay outside\n")
            subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
            subprocess.run(["git", "add", "site/compose.yml", "outer-secret.txt"],
                           cwd=outer, check=True)
            subprocess.run([
                "git", "-c", "user.email=sandbox@example.test", "-c", "user.name=Sandbox",
                "commit", "-qm", "initial",
            ], cwd=outer, check=True)
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=outer,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            (source / "dirty.yml").write_text("services: {}\n")
            push_calls = []
            real_run = sr.subprocess.run

            def run(*args, **kwargs):
                argv = args[0]
                if argv[:2] == ["git", "push"]:
                    push_calls.append(argv)
                    return _completed(returncode=0)
                return real_run(*args, **kwargs)

            with tempfile.TemporaryDirectory() as runtime, \
                 patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                 patch.object(sr.subprocess, "run", side_effect=run):
                pushed = sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, source, "/srv/deploy/example-site", "main",
                    source_root=source,
                )

            self.assertEqual(len(push_calls), 1)
            source_spec = push_calls[0][-1]
            self.assertTrue(source_spec.startswith(
                f"{pushed}:refs/heads/sandbox-source-{pushed}"
            ))
            committed = subprocess.run(
                ["git", "ls-tree", "-r", "--name-only", pushed],
                cwd=outer, capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            self.assertEqual(committed, ["compose.yml"])
            self.assertNotIn("outer-secret.txt", committed)

    def test_nested_source_ref_keeps_immutable_ref_and_subtree_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory)
            source = outer / "site"
            source.mkdir()
            (source / "compose.yml").write_text("services: {}\n")
            (outer / "outer-only.txt").write_text("outside\n")
            subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
            subprocess.run(["git", "add", "."], cwd=outer, check=True)
            subprocess.run([
                "git", "-c", "user.email=sandbox@example.test", "-c", "user.name=Sandbox",
                "commit", "-qm", "initial",
            ], cwd=outer, check=True)
            source_ref = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=outer,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            push_calls = []
            real_run = sr.subprocess.run

            def run(*args, **kwargs):
                argv = args[0]
                if argv[:2] == ["git", "push"]:
                    push_calls.append(argv)
                    return _completed(returncode=0)
                return real_run(*args, **kwargs)

            with tempfile.TemporaryDirectory() as runtime, \
                 patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                 patch.object(sr.subprocess, "run", side_effect=run):
                pushed = sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, source, "/srv/deploy/example-site", None,
                    source_ref="HEAD", resolved_sha=source_ref, source_root=source,
                )

            self.assertEqual(len(push_calls), 1)
            self.assertIn(f"refs/heads/sandbox-source-{pushed}", push_calls[0][-1])
            self.assertNotEqual(pushed, source_ref)
            committed = subprocess.run(
                ["git", "ls-tree", "-r", "--name-only", pushed],
                cwd=outer, capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            self.assertEqual(committed, ["compose.yml"])

    def test_nested_source_root_avoids_preseeded_full_tree_branch(self):
        """A legacy full-tree branch must survive nested subtree deployment."""
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory)
            source = outer / "site"
            source.mkdir()
            (source / "compose.yml").write_text("services: {}\n")
            (outer / "outer-only.txt").write_text("legacy outer file\n")
            subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
            subprocess.run(["git", "add", "."], cwd=outer, check=True)
            subprocess.run([
                "git", "-c", "user.email=sandbox@example.test", "-c", "user.name=Sandbox",
                "commit", "-qm", "legacy full tree",
            ], cwd=outer, check=True)
            full_tree_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=outer,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            bare = outer / "target.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            subprocess.run([
                "git", "push", str(bare), f"{full_tree_sha}:refs/heads/main",
            ], cwd=outer, check=True, capture_output=True, text=True)

            with tempfile.TemporaryDirectory() as runtime, \
                 patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                 patch.object(sr, "git_ssh_url", return_value=str(bare)):
                pushed = sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, source, "/srv/deploy/example-site", "main",
                    source_root=source,
                )

            main_names = subprocess.run(
                ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "refs/heads/main"],
                capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            staging_ref = f"refs/heads/sandbox-source-{pushed}"
            staged_names = subprocess.run(
                ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", staging_ref],
                capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            self.assertEqual(main_names, ["outer-only.txt", "site/compose.yml"])
            self.assertEqual(staged_names, ["compose.yml"])

    @patch("subprocess.run")
    def test_pushes_head_to_the_correct_branch_and_url(self, mock_run):
        revision = "a" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            _completed(returncode=0),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)), \
                 patch.object(sr, "_ensure_ssh_control_dir"), \
                 patch.object(sr, "_ssh_control_dir", return_value=Path('/fixture/s')), \
                 patch.dict(os.environ, {"PRESERVE_ME": "value"}):
                sha = sr.push_commits({"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                                       "/home/ubuntu/sandbox/deploy-src/proj", "main")
        self.assertEqual(sha, revision)
        push_args = mock_run.call_args_list[1][0][0]
        self.assertEqual(push_args[0], "git")
        self.assertEqual(push_args[1], "push")
        self.assertIn("ssh://ubuntu@1.2.3.4/home/ubuntu/sandbox/deploy-src/proj", push_args)
        self.assertIn(f"{revision}:refs/heads/main", push_args)
        push_env = mock_run.call_args_list[1][1]["env"]
        git_ssh = push_env["GIT_SSH_COMMAND"]
        self.assertEqual(push_env["PRESERVE_ME"], "value")
        self.assertIn("BatchMode=yes", git_ssh)
        self.assertIn("ConnectTimeout=10", git_ssh)
        self.assertIn("ControlMaster=auto", git_ssh)
        self.assertIn("ControlPersist=600", git_ssh)
        self.assertIn("%C", git_ssh)
        self.assertNotIn("ubuntu", git_ssh)
        self.assertNotIn("1.2.3.4", git_ssh)

    @patch("subprocess.run")
    def test_push_url_preserves_custom_ssh_port(self, mock_run):
        revision = "a" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            _completed(returncode=0),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                sr.push_commits({"ssh": "ubuntu@1.2.3.4:2222"}, "/local/proj",
                                 "/home/ubuntu/sandbox/deploy-src/proj", "main")
        push_args = mock_run.call_args_list[1][0][0]
        self.assertIn("ssh://ubuntu@1.2.3.4:2222/home/ubuntu/sandbox/deploy-src/proj",
                      push_args)
        self.assertEqual(
            shlex.split(mock_run.call_args_list[1][1]["env"]["GIT_SSH_COMMAND"])[-2:],
            ["-p", "2222"],
        )

    @patch("subprocess.run")
    def test_push_failure_is_not_replayed(self, mock_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout="a" * 40 + "\n"),
            _completed(returncode=255, stderr="ControlPath too long"),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                with self.assertRaises(RuntimeError):
                    sr.push_commits({"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                                     "/home/ubuntu/sandbox/deploy-src/proj", "main")
        self.assertEqual(mock_run.call_count, 2)

    @patch("subprocess.run")
    def test_non_fast_forward_push_has_a_safe_typed_failure(self, mock_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout="a" * 40 + "\n"),
            _completed(
                returncode=1,
                stderr=(
                    "! [rejected] latest -> latest (non-fast-forward)\n"
                    "error: failed to push some refs; fetch first\n"
                ),
            ),
        ]
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                with self.assertRaises(sr.RemoteBranchDiverged) as raised:
                    sr.push_commits(
                        {"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                        "/home/ubuntu/sandbox/deploy-src/proj", "latest",
                    )
        self.assertEqual(
            str(raised.exception),
            "remote deploy branch diverged; no branch update was applied; "
            "inspect the remote branch and explicitly reconcile it before "
            "retrying (force-push is disabled)",
        )
        self.assertEqual(mock_run.call_count, 2)

    @patch("subprocess.run")
    @patch("sandbox.core._remote._ensure_ssh_control_dir", side_effect=PermissionError("denied"))
    def test_push_uses_direct_ssh_when_control_directory_preparation_fails(
        self, mock_ensure, mock_run):
        revision = "a" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            _completed(returncode=0),
        ]
        sr.push_commits({"ssh": "ubuntu@1.2.3.4:2222"}, "/local/proj",
                        "/home/ubuntu/sandbox/deploy-src/proj", "main")
        mock_ensure.assert_called_once()
        self.assertEqual(mock_run.call_count, 2)  # resolve once, then push pinned SHA
        git_ssh = mock_run.call_args_list[1][1]["env"]["GIT_SSH_COMMAND"]
        self.assertIn("BatchMode=yes", git_ssh)
        self.assertIn("ConnectTimeout=10", git_ssh)
        self.assertEqual(shlex.split(git_ssh)[-2:], ["-p", "2222"])
        self.assertNotIn("ControlMaster=auto", git_ssh)
        self.assertNotIn("ControlPersist=600", git_ssh)

    @patch("subprocess.run")
    def test_never_references_origin_or_any_other_remote(self, mock_run):
        # Spec FR-008: deploy must succeed even for a branch never pushed to
        # GitHub/origin. Guards against a future change accidentally routing
        # through the project's OWN git remotes instead of pushing straight
        # to the VPS's deploy-target path.
        revision = "a" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=revision + "\n"),
            _completed(returncode=0),
        ]
        sr.push_commits({"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                         "/home/ubuntu/sandbox/deploy-src/proj", "wip-branch")
        push_args = mock_run.call_args_list[1][0][0]
        self.assertNotIn("origin", push_args)

    @patch("subprocess.run")
    def test_head_movement_after_resolution_cannot_change_pushed_or_returned_sha(self, mock_run):
        selected = "a" * 40
        moved = "b" * 40
        rev_parse_count = 0

        def run(args, **_kwargs):
            nonlocal rev_parse_count
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                rev_parse_count += 1
                revision = selected if rev_parse_count == 1 else moved
                return _completed(returncode=0, stdout=revision + "\n")
            return _completed(returncode=0)

        mock_run.side_effect = run
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                pushed = sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, "/local/proj",
                    "/home/ubuntu/sandbox/deploy-src/proj", "main",
                )

        self.assertEqual(pushed, selected)
        self.assertEqual(rev_parse_count, 1)
        push_args = mock_run.call_args_list[1].args[0]
        self.assertIn(f"{selected}:refs/heads/main", push_args)
        self.assertNotIn(moved, push_args)

    @patch("subprocess.run")
    def test_source_ref_resolves_full_sha_and_rejects_dirty_tree(self, mock_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout="A" * 40 + "\n"),
            _completed(returncode=0, stdout="diff --git a/x b/x\n"),
            _completed(returncode=0, stdout=""),
        ]
        with self.assertRaisesRegex(ValueError, "clean working tree"):
            sr.resolve_source_ref("/local/proj", "refs/tags/v1")
        self.assertEqual(mock_run.call_count, 3)
        self.assertTrue(all("commit" not in " ".join(map(str, call.args[0]))
                            for call in mock_run.call_args_list[1:]))

    @patch("subprocess.run")
    def test_source_ref_push_uses_sha_derived_immutable_destination(self, mock_run):
        sha = "b" * 40
        mock_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as runtime:
            with patch.object(sr, "RUNTIME_DIR", Path(runtime)):
                pushed = sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, "/local/proj", "/srv/deploy/proj",
                    None, source_ref="refs/tags/v1", resolved_sha=sha,
                )
        self.assertEqual(pushed, sha)
        push_args = mock_run.call_args_list[0].args[0]
        self.assertIn(f"{sha}:refs/heads/sandbox-source-{sha}", push_args)
        self.assertNotIn("git commit", " ".join(push_args))
        self.assertNotIn("git stash", " ".join(push_args))


def materialization_lease_stub():
    """Patch the lease protocol so a mocked ssh_run sees plain wire commands.

    Cases using it isolate reset/archive semantics. Protocol receipt and
    disconnect behavior is covered without this stub in
    test_remote_materialization_completion, including real Linux children.
    """
    from sandbox.core.remote_materialization import RemoteMaterializationLease

    def mutation_fixture(lease, action, *, command=None, input_data=None, timeout=10):
        if action == "run":
            wire = command
            lease.step += 1
        else:
            verb = "mkdir" if action == "acquire" else "rmdir"
            wire = f"{verb} -- {lease.parent}/{lease.name}"
        result = lease.transport(lease.remote, wire, timeout=timeout,
                                 **({"input_data": input_data} if input_data is not None else {}))
        return dict(schema_version=1, operation_id=lease.operation_id,
                    state={"acquire": "idle", "run": "complete", "release": "released"}[action],
                    step=lease.step, exit_code=result.returncode)
    return patch.object(RemoteMaterializationLease, "_call", mutation_fixture)


class TestCaptureAndApplyUncommitted(unittest.TestCase):
    def setUp(self):
        stub = materialization_lease_stub()
        stub.start()
        self.addCleanup(stub.stop)

    def test_dirty_overlay_identity_changes_with_untracked_file_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "new.txt")
            path.write_text("first")
            first = sr.dirty_overlay_identity(directory, "", ["new.txt"])
            path.write_text("second")
            second = sr.dirty_overlay_identity(directory, "", ["new.txt"])

        self.assertRegex(first, r"^sha256:[0-9a-f]{64}$")
        self.assertNotEqual(first, second)

    def test_public_deploy_snapshot_accepts_host_plus_file_and_byte_envelopes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = [f"empty-{index}" for index in range(4097)]
            for name in names:
                (root / name).touch()
            snapshot = sr.snapshot_dirty_overlay(root, "", names)
            self.assertEqual(snapshot["files"], 4097)
            with self.assertRaisesRegex(ValueError, "file limit"):
                sr.snapshot_dirty_overlay(root, "", names, max_files=4096)
            for index in range(4097, 10_001):
                name = f"empty-{index}"
                (root / name).touch()
                names.append(name)
            with self.assertRaisesRegex(ValueError, "file limit"):
                sr.snapshot_dirty_overlay(root, "", names)

        with tempfile.TemporaryDirectory() as directory:
            large = Path(directory, "large.bin")
            with large.open("wb") as stream:
                stream.truncate(64 * 1024 * 1024 + 1)
            snapshot = sr.snapshot_dirty_overlay(directory, "", ["large.bin"])
            self.assertEqual(snapshot["files"], 1)

        self.assertEqual(sr.DEPLOY_SNAPSHOT_MAX_FILES, 10_000)
        self.assertEqual(sr.DEPLOY_SNAPSHOT_MAX_BYTES, 512 * 1024 * 1024)

    def test_snapshot_byte_limit_refuses_before_transfer(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "payload.bin").write_bytes(b"ab")
            with self.assertRaisesRegex(ValueError, "byte limit"):
                sr.snapshot_dirty_overlay(
                    directory, "", ["payload.bin"], max_bytes=1,
                )

    def test_snapshot_limit_refusal_precedes_remote_capacity_admission(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(sr, "capture_uncommitted", return_value=("", ["payload"])), \
             patch.object(sr, "snapshot_dirty_overlay",
                          side_effect=ValueError("dirty deployment identity exceeds the file limit")), \
             patch.object(sr, "remote_network_capacity_admission") as admission, \
             patch.object(sr, "ensure_deploy_repo") as ensure:
            with self.assertRaisesRegex(ValueError, "file limit"):
                sr.deploy_exact_working_tree(
                    {"ssh": "example.test", "_remote_name": "myvps"}, directory,
                )
        admission.assert_not_called()
        ensure.assert_not_called()

    def test_exact_working_tree_deploy_accepts_detached_head(self):
        """db90e71e: a detached PR-review checkout deploys to an immutable source ref."""
        with tempfile.TemporaryDirectory() as directory:
            def git(*argv):
                subprocess.run(["git", *argv], cwd=directory, check=True, capture_output=True,
                               env={"PATH": os.environ.get("PATH", ""), "HOME": directory,
                                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
            git("init", "-q", "-b", "main")
            Path(directory, "a.txt").write_text("a")
            git("add", ".")
            git("commit", "-qm", "init")
            git("checkout", "-q", "--detach")
            self.assertIsNone(sr.current_branch(directory, allow_detached=True))
            def measured_update(*args, **kwargs):
                kwargs['content_receipt']['content_digest'] = 'sha256:' + 'f' * 64
                return 0
            with patch.object(sr, "remote_network_capacity_admission", return_value={"ok": True}), \
                 patch.object(sr, "ensure_deploy_repo", return_value="/srv/deploy/proj"), \
                 patch.object(sr, "push_commits", return_value="e" * 40) as push, \
                 patch.object(sr, "update_target_to", side_effect=measured_update):
                result = sr.deploy_exact_working_tree(
                    {"ssh": "example.test", "_remote_name": "myvps"}, directory,
                )
        self.assertEqual(result["commit"], "e" * 40)
        self.assertIsNone(push.call_args.args[3])
        self.assertTrue(push.call_args.kwargs["allow_detached"])

    def test_current_branch_names_a_non_git_root_plainly(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "is not a git checkout"):
                sr.current_branch(directory)

    @patch("sandbox.core._remote.ssh_run")
    def test_dirty_transfer_uses_the_exact_immutable_hashed_artifact(self, ssh_run):
        ssh_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "new.txt")
            path.write_bytes(b"snapshot-A")
            snapshot = sr.snapshot_dirty_overlay(directory, "", ["new.txt"])
            path.write_bytes(b"later-B")
            applied = sr.apply_uncommitted(
                {"ssh": "ubuntu@example.test"}, "/remote/project", directory,
                "", ["new.txt"], overlay_snapshot=snapshot,
            )
            current = sr.snapshot_dirty_overlay(directory, "", ["new.txt"])

        payload = next(call.kwargs["input_data"] for call in ssh_run.call_args_list
                       if call.kwargs.get("input_data") is not None)
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
            transferred = archive.extractfile("new.txt").read()
        self.assertEqual(applied, 1)
        self.assertEqual(payload, snapshot["archive"])
        self.assertEqual(transferred, b"snapshot-A")
        self.assertNotEqual(snapshot["identity"], current["identity"])

    def test_appledouble_filter_is_basename_only(self):
        kept, skipped = sr.filter_appledouble_paths([
            "._root-sidecar", "nested/._nested-sidecar", ".env",
            "nested/.env", "notes._suffix",
        ])
        self.assertEqual(skipped, 2)
        self.assertEqual(kept, [".env", "nested/.env", "notes._suffix"])

    def test_deploy_descriptor_includes_primary_but_not_machine_override(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "sandbox.config.json").write_text('{"slug":"demo"}')
            (root / "sandbox.config.override.json").write_text(
                '{"plugins":{"private":"/machine/path"}}'
            )

            self.assertEqual(
                sr.deploy_project_descriptor_files(root),
                ["sandbox.config.json"],
            )

    @patch("subprocess.run")
    def test_capture_returns_diff_and_untracked_files(self, mock_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout="diff --git a/f.php b/f.php\n+x\n"),
            _completed(returncode=0, stdout="M  f.php\n?? new-file.txt\n?? sub/new2.txt\n"),
        ]
        diff_text, untracked = sr.capture_uncommitted("/local/proj")
        self.assertIn("diff --git", diff_text)
        self.assertEqual(untracked, ["new-file.txt", "sub/new2.txt"])

    @patch("subprocess.run")
    def test_capture_excludes_appledouble_untracked_but_keeps_dotfiles(self, mock_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout=""),
            _completed(
                returncode=0,
                stdout=(
                    "?? ._root-sidecar\n"
                    "?? .env\n"
                    "?? nested/._nested-sidecar\n"
                    "?? nested/.env\n"
                ),
            ),
        ]
        diagnostic = StringIO()
        with redirect_stderr(diagnostic):
            diff_text, untracked = sr.capture_uncommitted("/local/proj")
        self.assertEqual(diff_text, "")
        self.assertEqual(untracked, [".env", "nested/.env"])
        self.assertIn("skipped 2", diagnostic.getvalue())
        self.assertNotIn("._root-sidecar", diagnostic.getvalue())
        self.assertNotIn("nested/._nested-sidecar", diagnostic.getvalue())

    @patch("subprocess.run")
    def test_capture_ignores_tracked_appledouble_only_diff(self, mock_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout="diff --git a/._tracked b/._tracked\n"),
            _completed(returncode=0, stdout=" M ._tracked\n"),
        ]
        with redirect_stderr(StringIO()):
            diff_text, untracked = sr.capture_uncommitted("/local/proj")
        self.assertEqual(diff_text, "")
        self.assertEqual(untracked, [])

    @patch("subprocess.run")
    def test_uses_untracked_files_all_so_nested_new_files_are_not_collapsed(self, mock_run):
        # Real bug caught only by live-verifying against an actual remote (a
        # mocked porcelain string can't reveal this -- the mock has to assume
        # the shape it's testing): plain `git status --porcelain` collapses a
        # brand-new untracked DIRECTORY to just its directory name (`subdir/`)
        # rather than listing files inside it. Without `--untracked-files=all`,
        # apply_uncommitted's `local_path.is_file()` check would silently skip
        # every file inside a new untracked directory (a directory is never
        # a file), and it would never transfer.
        mock_run.side_effect = [
            _completed(returncode=0, stdout=""),
            _completed(returncode=0, stdout="?? subdir/nested.txt\n"),
        ]
        sr.capture_uncommitted("/local/proj")
        status_call_args = mock_run.call_args_list[1][0][0]
        self.assertIn("--untracked-files=all", status_call_args)

    @patch("subprocess.run")
    def test_replace_not_stack_resets_before_applying(self, mock_run):
        # Verifies the ORDER: reset_target_to must run (and succeed) before
        # apply_uncommitted's diff-apply step -- this is what makes a second
        # deploy replace rather than stack (spec FR-007).
        mock_run.return_value = _completed(returncode=0)
        calls = []

        def record(*args, **kwargs):
            calls.append(args[0])
            return _completed(returncode=0)

        mock_run.side_effect = record
        entry = {"ssh": "ubuntu@1.2.3.4"}
        sr.reset_target_to(entry, "/home/ubuntu/sandbox/deploy-src/proj", "abc1234")
        with patch("sandbox.core._remote.ssh_run", return_value=_completed(returncode=0)):
            sr.apply_uncommitted(entry, "/home/ubuntu/sandbox/deploy-src/proj",
                                  "/local/proj", "diff --git a/f b/f\n+x\n", [])
        # reset happened via ssh_run (subprocess.run under the hood) before apply
        reset_call = [c for c in calls if "git reset --hard abc1234" in " ".join(c)]
        self.assertTrue(reset_call, "expected a git reset --hard call")

    @patch("subprocess.run")
    def test_reset_also_removes_untracked_files_left_by_a_prior_deploy(self, mock_run):
        # Real bug caught by /speckit-analyze: `git reset --hard` alone only
        # rewinds TRACKED files -- it does nothing about an untracked file a
        # PREVIOUS deploy transferred. Without also cleaning those, a file
        # added in deploy #1 and later deleted locally would survive on the
        # VPS forever, breaking the "replace, not stack" guarantee (FR-007)
        # for exactly that class of file.
        mock_run.return_value = _completed(returncode=0)
        sr.reset_target_to({"ssh": "ubuntu@1.2.3.4"},
                            "/home/ubuntu/sandbox/deploy-src/proj", "abc1234")
        joined = next(
            " ".join(call.args[0]) for call in mock_run.call_args_list
            if "git reset --hard abc1234" in " ".join(call.args[0])
        )
        self.assertIn("git reset --hard abc1234", joined)
        self.assertIn("git clean -fd", joined)
        # order matters: reset must come before clean
        self.assertLess(joined.index("git reset --hard"), joined.index("git clean -fd"))

    @patch("sandbox.core._remote.ssh_run")
    def test_reset_uses_remote_supervisor_and_client_grace(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)

        sr.reset_target_to(
            {"ssh": "ubuntu@1.2.3.4"},
            "/home/ubuntu/sandbox/deploy-src/proj",
            "abc1234",
        )

        reset_call = next(
            call for call in mock_ssh_run.call_args_list
            if "git reset --hard abc1234" in call.args[1]
        )
        command = reset_call.args[1]
        timeout = reset_call.kwargs["timeout"]
        self.assertIn(
            "exec timeout --signal=TERM --kill-after=15s 120s sh -c",
            command,
        )
        self.assertIn("git reset --hard abc1234", command)
        self.assertIn("git clean -fd", command)
        self.assertEqual(timeout, 150)

    @patch("sandbox.core._remote.ssh_run")
    def test_reset_reports_remote_supervisor_timeout(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(returncode=0), _completed(returncode=124),
            _completed(returncode=0),
        ]

        with self.assertRaisesRegex(RuntimeError, "remote reset timed out after 120s"):
            sr.reset_target_to(
                {"ssh": "ubuntu@1.2.3.4"},
                "/home/ubuntu/sandbox/deploy-src/proj",
                "abc1234",
            )

    @patch("sandbox.core._remote.ssh_run")
    @patch("subprocess.run")
    def test_apply_counts_tracked_and_untracked_files(self, mock_run, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        # subprocess.run is used only to resolve the tracked changed/deleted
        # path set. Python builds the immutable transfer artifact in memory.
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d)
            (proj / "a.php").write_text("x")
            (proj / "b.php").write_text("y")
            mock_run.side_effect = [
                _completed(returncode=0, stdout="a.php\n"),  # git diff --name-only
                _completed(returncode=0, stdout=""),           # git diff deleted
            ]
            applied = sr.apply_uncommitted(
                {"ssh": "ubuntu@1.2.3.4"}, "/home/ubuntu/sandbox/deploy-src/proj",
                str(proj), "diff --git a/x b/x\n+y\n", ["b.php"],
            )
            self.assertEqual(applied, 2)  # 1 tracked-diff file + 1 untracked file
            transfer = next(call for call in mock_ssh_run.call_args_list
                            if call.kwargs.get("input_data") is not None)
            with tarfile.open(fileobj=io.BytesIO(transfer.kwargs["input_data"]),
                              mode="r:") as archive:
                self.assertEqual(set(archive.getnames()), {"a.php", "b.php"})

    @patch("sandbox.core._remote.ssh_run")
    def test_streamed_dirty_files_use_one_remote_session(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d)
            (proj / "b.php").write_text("y")
            sr.apply_uncommitted(
                {"ssh": "ubuntu@1.2.3.4:2222"},
                "/home/ubuntu/sandbox/deploy-src/proj",
                str(proj), "", ["b.php"],
            )
            transfers = [call for call in mock_ssh_run.call_args_list
                         if call.kwargs.get("input_data") is not None]
            self.assertEqual(len(transfers), 1)
            self.assertIn("/home/ubuntu/sandbox/deploy-src/proj", transfers[0].args[1])

    def test_explicit_deploy_include_expands_ignored_build_directory(self):
        with tempfile.TemporaryDirectory() as d:
            project = Path(d)
            vendor = project / "vendor"
            vendor.mkdir()
            (vendor / "autoload.php").write_text("<?php")
            selected = sr.validate_deploy_include_paths(project, ["vendor"])
            self.assertEqual(selected, ["vendor/autoload.php"])
            with self.assertRaisesRegex(ValueError, "sensitive"):
                sr.validate_deploy_include_paths(project, [".env"])

    @patch("sandbox.core._remote.ssh_run")
    def test_explicit_deploy_include_is_transferred_even_when_gitignored(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as d:
            project = Path(d)
            vendor = project / "vendor"
            vendor.mkdir()
            (vendor / "autoload.php").write_text("<?php")
            applied = sr.apply_uncommitted(
                {"ssh": "ubuntu@1.2.3.4"}, "/remote/project", project,
                "", [], ["vendor"],
            )
            self.assertEqual(applied, 1)
            transfers = [
                call for call in mock_ssh_run.call_args_list
                if call.kwargs.get("input_data") is not None
            ]
            self.assertEqual(len(transfers), 1)
            with tarfile.open(fileobj=io.BytesIO(transfers[0].kwargs["input_data"]),
                              mode="r:") as archive:
                self.assertEqual(archive.getnames(), ["vendor/autoload.php"])

    @patch("sandbox.core._remote.ssh_run")
    def test_dirty_archive_excludes_sidecars_and_preserves_dotfiles_bytes(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        with tempfile.TemporaryDirectory() as d:
            project = Path(d)
            nested = project / "nested"
            nested.mkdir()
            (project / "._root-sidecar").write_bytes(b"sidecar-root")
            (nested / "._nested-sidecar").write_bytes(b"sidecar-nested")
            (project / ".env").write_bytes(b"SECRET=keep-this-byte-sequence\x00\xff")
            (nested / ".env").write_bytes(b"NESTED=keep")
            (project / "ordinary.bin").write_bytes(b"\x00\x01\xfe\xff")
            untracked = [
                "._root-sidecar", "nested/._nested-sidecar", ".env",
                "nested/.env", "ordinary.bin",
            ]
            diagnostic = StringIO()
            with redirect_stderr(diagnostic):
                applied = sr.apply_uncommitted(
                    {"ssh": "ubuntu@1.2.3.4"}, "/remote/project", project,
                    "", untracked,
                )
            self.assertEqual(applied, 3)
            self.assertIn("skipped 2", diagnostic.getvalue())
            self.assertNotIn("._root-sidecar", diagnostic.getvalue())
            archive_bytes = next(
                call.kwargs["input_data"] for call in mock_ssh_run.call_args_list
                if call.kwargs.get("input_data") is not None
            )
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
                members = {
                    member.name[2:] if member.name.startswith("./") else member.name
                    for member in archive.getmembers()
                }
                self.assertEqual(
                    members,
                    {".env", "nested/.env", "ordinary.bin"},
                )
                files = {
                    (member.name[2:] if member.name.startswith("./") else member.name):
                    archive.extractfile(member).read()
                    for member in archive.getmembers() if member.isfile()
                }
                self.assertEqual(files[".env"], b"SECRET=keep-this-byte-sequence\x00\xff")
                self.assertEqual(files["nested/.env"], b"NESTED=keep")
                self.assertEqual(files["ordinary.bin"], b"\x00\x01\xfe\xff")

    @patch("sandbox.core._remote.ssh_run")
    @patch("sandbox.core._remote.ssh_run_batch")
    @patch("subprocess.run")
    def test_apply_removes_deleted_tracked_files(self, mock_run, mock_ssh_run_batch,
                                                 mock_ssh_run):
        mock_run.side_effect = [
            _completed(returncode=0, stdout="gone.php\n"),  # git diff --name-only
            _completed(returncode=0, stdout="gone.php\n"),  # git diff deleted
        ]
        mock_ssh_run.return_value = _completed(returncode=0)
        mock_ssh_run_batch.return_value = _completed(returncode=0)
        applied = sr.apply_uncommitted(
            {"ssh": "ubuntu@1.2.3.4"}, "/home/ubuntu/sandbox/deploy-src/proj",
            "/local/proj", "diff --git a/gone.php b/gone.php\n", [],
        )
        self.assertEqual(applied, 1)
        mock_ssh_run_batch.assert_not_called()
        rm_call = next(call for call in mock_ssh_run.call_args_list
                       if "xargs -0 rm -f --" in call.args[1])
        self.assertNotIn("gone.php", rm_call.args[1])  # paths travel on stdin
        self.assertEqual(rm_call.kwargs["input_data"],
                         b"/home/ubuntu/sandbox/deploy-src/proj/gone.php")

    @patch("sandbox.core._remote.ssh_run")
    @patch("subprocess.run")
    def test_missing_untracked_file_is_skipped_not_erroring(self, mock_run, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        mock_run.return_value = _completed(returncode=0)
        applied = sr.apply_uncommitted(
            {"ssh": "ubuntu@1.2.3.4"}, "/home/ubuntu/sandbox/deploy-src/proj",
            "/nonexistent/local/proj", "", ["does-not-exist.txt"],
        )
        self.assertEqual(applied, 0)


class TestCurrentBranch(unittest.TestCase):
    @patch("subprocess.run")
    def test_returns_branch_name(self, mock_run):
        mock_run.return_value = _completed(returncode=0, stdout="main\n")
        self.assertEqual(sr.current_branch("/local/proj"), "main")

    @patch("subprocess.run")
    def test_raises_on_detached_head(self, mock_run):
        mock_run.return_value = _completed(returncode=0, stdout="HEAD\n")
        with self.assertRaises(RuntimeError):
            sr.current_branch("/local/proj")

    @patch("subprocess.run")
    def test_allows_detached_head_for_remote_source_staging(self, mock_run):
        mock_run.return_value = _completed(returncode=0, stdout="HEAD\n")
        self.assertIsNone(sr.current_branch("/local/proj", allow_detached=True))

    @patch("subprocess.run")
    def test_detached_working_tree_push_uses_sha_ref(self, mock_run):
        sha = "c" * 40
        mock_run.side_effect = [
            _completed(returncode=0, stdout=sha + "\n"),
            _completed(returncode=0),
        ]
        with tempfile.TemporaryDirectory() as runtime, \
             patch.object(sr, "RUNTIME_DIR", Path(runtime)):
            pushed = sr.push_commits(
                {"ssh": "ubuntu@1.2.3.4"}, "/local/proj", "/srv/deploy/proj",
                None, allow_detached=True,
            )
        self.assertEqual(pushed, sha)
        push_args = mock_run.call_args_list[1].args[0]
        self.assertIn(f"{sha}:refs/heads/sandbox-source-{sha}", push_args)

    def test_push_still_rejects_missing_branch_without_detached_opt_in(self):
        with patch.object(sr, "git_ssh_url", return_value="ssh://remote/srv/deploy/proj"), \
             patch("subprocess.run", return_value=_completed(returncode=0, stdout="d" * 40 + "\n")):
            with self.assertRaisesRegex(ValueError, "deploy branch is required"):
                sr.push_commits(
                    {"ssh": "ubuntu@1.2.3.4"}, "/local/proj", "/srv/deploy/proj", None,
                )


class TestCmdRemoteAdd(unittest.TestCase):
    def test_add_requires_ssh_url(self):
        args = MagicMock(name="myvps", ssh_url=None, json=False)
        args.name = "myvps"
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                with self.assertRaises(SystemExit):
                    remote_cmd._cmd_add(args, as_json=False)

    def test_add_registers_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock(storage_floor_gb=None)
                args.name = "myvps"
                args.ssh_url = "ssh://ubuntu@1.2.3.4"
                remote_cmd._cmd_add(args, as_json=False)
                remote_cmd._cmd_add(args, as_json=False)
                self.assertEqual(len(sr.list_remotes()), 1)
                self.assertEqual(sr.get_remote("myvps")["ssh"], "ubuntu@1.2.3.4")

    def test_add_preserves_custom_ssh_port_in_normalized_form(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock(storage_floor_gb=None)
                args.name = "myvps"
                args.ssh_url = "ssh://ubuntu@1.2.3.4:2222"
                remote_cmd._cmd_add(args, as_json=False)
                self.assertEqual(sr.get_remote("myvps")["ssh"], "ubuntu@1.2.3.4:2222")

    def test_add_json_does_not_return_ssh_target(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock(ssh_url="ssh://ubuntu@1.2.3.4", json=True, storage_floor_gb=None)
                args.name = "myvps"
                with patch("builtins.print") as mock_print:
                    remote_cmd._cmd_add(args, as_json=True)
                output = mock_print.call_args[0][0]
                self.assertNotIn("ubuntu@1.2.3.4", output)
                self.assertTrue(json.loads(output)["ssh_configured"])

    def test_add_records_origin_addresses(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock(ssh_url="ssh://ubuntu@1.2.3.4", json=True,
                                 ipv4="203.0.113.7", ipv6="2001:db8::7", front_door=None, storage_floor_gb=None)
                args.name = "myvps"
                with patch("builtins.print") as mock_print:
                    remote_cmd._cmd_add(args, as_json=True)
                entry = sr.get_remote("myvps")
                self.assertEqual(entry["origin_ipv4"], "203.0.113.7")
                self.assertEqual(entry["origin_ipv6"], "2001:db8::7")
                result = json.loads(mock_print.call_args[0][0])
                self.assertTrue(result["origin_ipv4_configured"])
                self.assertTrue(result["origin_ipv6_configured"])

    def test_registration_busy_is_a_structured_error(self):
        args = MagicMock(action="add", json=True)
        with patch.object(remote_cmd, "_cmd_add",
                          side_effect=TimeoutError("remote_registration_busy")), \
             patch("builtins.print") as mock_print:
            with self.assertRaises(SystemExit) as raised:
                remote_cmd.cmd_remote({}, args)
        self.assertNotEqual(raised.exception.code, 0)
        result = json.loads(mock_print.call_args[0][0])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "remote_registration_busy")
        self.assertIn("retry", result["error"]["hint"])

    def test_list_never_returns_ssh_target(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = MagicMock()
                with patch.object(sr, "check_reachable_diagnostic", return_value={
                    "reachable": True, "state": "reachable", "latency_ms": 1,
                }), \
                     patch("builtins.print") as mock_print:
                    remote_cmd._cmd_list(args, as_json=True)
                output = mock_print.call_args[0][0]
                self.assertNotIn("ubuntu@1.2.3.4", output)
                self.assertTrue(json.loads(output)["remotes"][0]["ssh_configured"])


class TestCmdRemoteRemove(unittest.TestCase):
    def test_remove_never_calls_ssh(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = MagicMock()
                args.name = "myvps"
                with patch("subprocess.run") as mock_run:
                    remote_cmd._cmd_remove(args, as_json=False)
                    mock_run.assert_not_called()
                self.assertIsNone(sr.get_remote("myvps"))


class TestUploadRuntimeSource(unittest.TestCase):
    REVISION = "a" * 40

    def setUp(self):
        # These cover the upload path; the remote fetch has its own tests.
        environment = patch.dict(os.environ, {"SANDBOX_RUNTIME_SOURCE_FETCH": "0"})
        environment.start()
        self.addCleanup(environment.stop)

    def _upload_archive_with_links(self, links):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"
            home = Path(directory) / "sandbox"
            root.mkdir()
            run_test_process(("git", "init", "-q", str(root)), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.email",
                              "test@example.test"), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.name", "Test"),
                             check=True)
            (root / "sandbox/hosting/images").mkdir(parents=True)
            (root / "sandbox/hosting/images/staging_helper.py").write_text("# helper\n")
            (root / "skills").mkdir()
            (root / "skills/SKILL.md").write_text("safe\n")
            (root / "sb").write_text("#!/bin/sh\n")
            for name, target in links:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(target)
            run_test_process(("git", "-C", str(root), "add", "."), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "links"), check=True)
            revision = run_test_process(
                ("git", "-C", str(root), "rev-parse", "HEAD"),
                capture_output=True, text=True, check=True,
            ).stdout.strip()

            def execute_remote(_target, command, *, input_data, timeout):
                return run_test_process(
                    ("/bin/sh", "-c", command), input=input_data,
                    capture_output=True, env={"SANDBOX_HOME": str(home)}, timeout=timeout,
                )

            portable_publish = (
                "import os,sys; source,target=sys.argv[1:]; os.rename(source,target); "
                "fd=os.open(os.path.dirname(target),os.O_RDONLY|os.O_DIRECTORY); "
                "os.fsync(fd); os.close(fd)"
            )
            with patch.object(remote_cmd, "ROOT", root), patch.object(
                    sr, "ssh_process", side_effect=execute_remote), patch.object(
                    remote_cmd, "_RUNTIME_SOURCE_PUBLISH_PROGRAM", portable_publish):
                return remote_cmd._upload_runtime_source(
                    "host", source_revision=revision,
                )

    def _exercise_publish_failure(self, publish_program, cleanup_program=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"
            home = Path(directory) / "sandbox"
            root.mkdir()
            run_test_process(("git", "init", "-q", str(root)), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.email",
                              "test@example.test"), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.name", "Test"),
                             check=True)
            (root / "sandbox/hosting/images").mkdir(parents=True)
            (root / "sandbox/hosting/images/staging_helper.py").write_text("# helper\n")
            (root / "sb").write_text("#!/bin/sh\n")
            run_test_process(("git", "-C", str(root), "add", "."), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "publish"), check=True)
            revision = run_test_process(
                ("git", "-C", str(root), "rev-parse", "HEAD"),
                capture_output=True, text=True, check=True,
            ).stdout.strip()

            def execute_remote(_target, command, *, input_data, timeout):
                return run_test_process(
                    ("/bin/sh", "-c", command), input=input_data,
                    capture_output=True, env={"SANDBOX_HOME": str(home)}, timeout=timeout,
                )

            cleanup = (cleanup_program if cleanup_program is not None
                       else remote_cmd._RUNTIME_SOURCE_CLEANUP_PROGRAM)
            with patch.object(remote_cmd, "ROOT", root), \
                    patch.object(sr, "ssh_process", side_effect=execute_remote), \
                    patch.object(remote_cmd, "_RUNTIME_SOURCE_PUBLISH_PROGRAM",
                                 publish_program), \
                    patch.object(remote_cmd, "_RUNTIME_SOURCE_CLEANUP_PROGRAM", cleanup):
                try:
                    remote_cmd._upload_runtime_source("host", source_revision=revision)
                except RuntimeError as exc:
                    return exc, sorted(path.name for path in home.iterdir())
            self.fail("synthetic publication failure unexpectedly succeeded")

    def test_upload_timeout_validation_is_exact_and_bounded(self):
        self.assertEqual(remote_cmd._normalize_runtime_source_upload_timeout(1), 1)
        self.assertEqual(remote_cmd._normalize_runtime_source_upload_timeout(7200), 7200)
        for value in (True, False, 0, 7201, 1.0, "300", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                remote_cmd._normalize_runtime_source_upload_timeout(value)

    def test_upload_timeout_rejects_int_subclasses_without_comparison(self):
        class EvilInt(int):
            def __ge__(self, other): raise RuntimeError("hostile comparison")
            def __le__(self, other): raise RuntimeError("hostile comparison")
        with self.assertRaises(ValueError):
            remote_cmd._normalize_runtime_source_upload_timeout(EvilInt(300))

    @patch.object(sr, "ssh_process")
    @patch.object(remote_cmd, "_assert_clean_source_revision")
    @patch("subprocess.run")
    def test_packages_exact_git_object_and_rechecks_before_contact(
            self, run, clean, ssh_process):
        run.return_value = _completed(returncode=0, stdout=b"archive", stderr=b"")
        ssh_process.return_value = _completed(returncode=0, stdout=b"", stderr=b"")
        remote_cmd._upload_runtime_source(
            "ubuntu@1.2.3.4", source_revision=self.REVISION)
        argv = run.call_args.args[0]
        self.assertEqual(argv, (
            "git", "-C", str(ROOT), "archive", "--format=tar.gz", self.REVISION,
            "--", ".",
        ))
        self.assertEqual(clean.call_args_list,
                         [call(self.REVISION), call(self.REVISION)])
        self.assertEqual(ssh_process.call_args.kwargs["input_data"], b"archive")
        command = ssh_process.call_args.args[1]
        self.assertIn(".sb-src-stage-", command)
        self.assertIn("$temporary/tree", command)
        self.assertNotIn('tar -xzf - -C "$sandbox_home/sb-src"', command)
        self.assertNotIn('"$stage/tree" "$sandbox_home/sb-src"', command)

    @patch.object(sr, "ssh_process")
    @patch.object(remote_cmd, "_assert_clean_source_revision",
                  side_effect=RuntimeError("local Sandbox source is dirty"))
    def test_dirty_source_refuses_before_packaging_or_remote_contact(self, _clean, ssh_process):
        with patch("subprocess.run") as run, self.assertRaisesRegex(RuntimeError, "dirty"):
            remote_cmd._upload_runtime_source(
                "ubuntu@1.2.3.4", source_revision=self.REVISION)
        run.assert_not_called()
        ssh_process.assert_not_called()

    @patch.object(sr, "ssh_process")
    @patch.object(remote_cmd, "_assert_clean_source_revision",
                  side_effect=[None, RuntimeError("revision changed")])
    @patch("subprocess.run")
    def test_concurrent_mutation_refuses_before_remote_contact(self, run, _clean, ssh_process):
        run.return_value = _completed(returncode=0, stdout=b"archive", stderr=b"")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            remote_cmd._upload_runtime_source(
                "ubuntu@1.2.3.4", source_revision=self.REVISION)
        ssh_process.assert_not_called()

    @patch.object(remote_cmd, "_assert_clean_source_revision")
    @patch("subprocess.run")
    def test_archive_failure_and_timeout_are_typed_before_remote_contact(self, run, _clean):
        run.return_value = _completed(returncode=2, stdout=b"", stderr=b"archive failed")
        with self.assertRaisesRegex(RuntimeError, "could not package"):
            remote_cmd._upload_runtime_source(
                "ubuntu@1.2.3.4", source_revision=self.REVISION)
        run.side_effect = subprocess.TimeoutExpired("git archive", 300)
        with self.assertRaisesRegex(remote_cmd.RemoteRuntimeSourceTimeout, "packaging timed out"):
            remote_cmd._upload_runtime_source(
                "ubuntu@1.2.3.4", source_revision=self.REVISION)

    @patch.object(sr, "ssh_process")
    @patch.object(remote_cmd, "_assert_clean_source_revision")
    @patch("subprocess.run")
    def test_upload_timeout_preserves_unknown_and_custom_bound(
            self, run, _clean, ssh_process):
        run.return_value = _completed(returncode=0, stdout=b"archive", stderr=b"")
        ssh_process.side_effect = subprocess.TimeoutExpired("ssh", 7200)
        with self.assertRaisesRegex(remote_cmd.RemoteRuntimeSourceTimeout,
                                    "completion is unknown"):
            remote_cmd._upload_runtime_source(
                "ubuntu@1.2.3.4", source_revision=self.REVISION, upload_timeout=7200)
        self.assertEqual(run.call_args.kwargs["timeout"], 300)
        self.assertEqual(ssh_process.call_args.kwargs["timeout"], 7200)

    def test_clean_guard_covers_tracked_untracked_deleted_and_head_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_test_process(("git", "init", "-q", str(root)), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.email", "test@example.test"),
                           check=True)
            run_test_process(("git", "-C", str(root), "config", "user.name", "Test"), check=True)
            tracked = root / "tracked.txt"; tracked.write_text("v1")
            run_test_process(("git", "-C", str(root), "add", "tracked.txt"), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "base"), check=True)
            revision = run_test_process(("git", "-C", str(root), "rev-parse", "HEAD"),
                                      capture_output=True, text=True, check=True).stdout.strip()
            with patch.object(remote_cmd, "ROOT", root):
                remote_cmd._assert_clean_source_revision(revision)
                for mutation in ("tracked", "untracked", "deleted"):
                    with self.subTest(mutation=mutation):
                        if mutation == "tracked": tracked.write_text("v2")
                        elif mutation == "untracked": (root / "untracked.txt").write_text("x")
                        else: tracked.unlink()
                        name = "untracked.txt" if mutation == "untracked" else "tracked.txt"
                        with self.assertRaisesRegex(RuntimeError, f"dirty.*Changed: {name}[.]"):
                            remote_cmd._assert_clean_source_revision(revision)
                        # Restore only this fixture's known tracked file.
                        tracked.write_text("v1")
                        (root / "untracked.txt").unlink(missing_ok=True)
                with self.assertRaisesRegex(RuntimeError, "revision changed"):
                    remote_cmd._assert_clean_source_revision("b" * 40)

    def test_a_changed_feature_selection_is_not_a_dirty_source(self):
        selection = ".specify/feature.json"
        for porcelain in (f"?? {selection}\0", f" M {selection}\0", f"M  {selection}\0", f" D {selection}\0"):
            self.assertEqual(remote_cmd._without_local_selection(porcelain.encode()), b"", porcelain)
        for kept in (f"?? {selection}.bak\0", f"?? sub/{selection}\0", "?? .specify/other.json\0",
                     f"R  {selection}\0sandbox/cli.py\0", f"R  new.json\0{selection}\0"):
            changes = f" M {selection}\0{kept}".encode()
            self.assertEqual(remote_cmd._without_local_selection(changes), kept.encode())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for argv in (("init", "-q"), ("-c", "user.email=t@example.test", "-c", "user.name=T",
                                          "commit", "-q", "--allow-empty", "-m", "base")):
                run_test_process(("git", "-C", str(root), *argv), check=True)
            revision = run_test_process(("git", "-C", str(root), "rev-parse", "HEAD"),
                                        capture_output=True, text=True, check=True).stdout.strip()
            (root / ".specify").mkdir()
            (root / selection).write_text("{}")
            with patch.object(remote_cmd, "ROOT", root):
                remote_cmd._assert_clean_source_revision(revision)
                (root / "other.txt").write_text("x")
                with self.assertRaisesRegex(RuntimeError, "Changed: other.txt[.]"):
                    remote_cmd._assert_clean_source_revision(revision)

    def test_dirty_paths_are_bounded_and_control_characters_are_quoted(self):
        porcelain = b"R  new.txt\0old.txt\0" + b"".join(b"?? f%d\0" % i for i in range(6)) + b" M a\x1b[31m\0"
        text = remote_cmd._changed_paths(porcelain)
        self.assertEqual(text, "new.txt, f0, f1, f2, f3 and 3 more")
        self.assertNotIn("\x1b", remote_cmd._changed_paths(b" M a\x1b[31m\0"))

    @patch.object(sr, "ssh_process")
    def test_uploaded_archive_bytes_are_bound_to_exact_clean_sha(self, ssh_process):
        ssh_process.return_value = _completed(returncode=0, stdout=b"", stderr=b"")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_test_process(("git", "init", "-q", str(root)), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.email", "test@example.test"),
                           check=True)
            run_test_process(("git", "-C", str(root), "config", "user.name", "Test"), check=True)
            (root / "runtime.py").write_text("exact-v1\n")
            run_test_process(("git", "-C", str(root), "add", "runtime.py"), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "exact"), check=True)
            revision = run_test_process(("git", "-C", str(root), "rev-parse", "HEAD"),
                                      capture_output=True, text=True, check=True).stdout.strip()
            with patch.object(remote_cmd, "ROOT", root):
                remote_cmd._upload_runtime_source(
                    "ubuntu@1.2.3.4", source_revision=revision)
            archive_bytes = ssh_process.call_args.kwargs["input_data"]
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
                self.assertEqual(archive.extractfile("runtime.py").read(), b"exact-v1\n")

    @patch.object(sr, "ssh_process")
    @patch.object(remote_cmd, "_assert_clean_source_revision")
    def test_current_git_archive_excludes_only_known_escaping_skill_links(
            self, _clean, ssh_process):
        ssh_process.return_value = _completed(returncode=0, stdout=b"", stderr=b"")
        revision = run_test_process(
            ("git", "-C", str(ROOT), "rev-parse", "HEAD"),
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        remote_cmd._upload_runtime_source("host", source_revision=revision)
        archive_bytes = ssh_process.call_args.kwargs["input_data"]
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            names = set(archive.getnames())
        self.assertTrue(set(remote_cmd._RUNTIME_SOURCE_ARCHIVE_EXCLUDES).isdisjoint(names))
        self.assertTrue({
            "sb",
            "sandbox/__init__.py",
            "sandbox/cli.py",
            "sandbox/core/_remote.py",
            "sandbox/services/runtime_revision.py",
            "sandbox/hosting/images/staging_helper.py",
            "scripts/install-remote.sh",
            "scripts/provision_image_stage_helper.py",
        }.issubset(names))

    @patch.object(sr, "ssh_process")
    def test_new_exact_archive_cannot_retain_a_deleted_stale_file(self, ssh_process):
        ssh_process.return_value = _completed(returncode=0, stdout=b"", stderr=b"")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_test_process(("git", "init", "-q", str(root)), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.email", "test@example.test"), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.name", "Test"), check=True)
            (root / "keep").write_text("v1"); (root / "stale").write_text("remove")
            run_test_process(("git", "-C", str(root), "add", "."), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "first"), check=True)
            (root / "stale").unlink(); (root / "keep").write_text("v2")
            run_test_process(("git", "-C", str(root), "add", "-u"), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "second"), check=True)
            revision = run_test_process(("git", "-C", str(root), "rev-parse", "HEAD"),
                                      capture_output=True, text=True, check=True).stdout.strip()
            with patch.object(remote_cmd, "ROOT", root):
                remote_cmd._upload_runtime_source("host", source_revision=revision)
            with tarfile.open(fileobj=io.BytesIO(ssh_process.call_args.kwargs["input_data"]),
                              mode="r:gz") as archive:
                self.assertIn("keep", archive.getnames())
                self.assertNotIn("stale", archive.getnames())

    def test_internal_parent_link_that_stays_in_archive_root_is_accepted(self):
        staged = self._upload_archive_with_links(((".claude/skills", "../skills"),))
        self.assertRegex(staged["stage_name"], r"^\.sb-src-stage-[0-9a-f]{12}-")

    def test_parent_link_that_escapes_archive_root_is_rejected_with_phase(self):
        with self.assertRaisesRegex(RuntimeError, r"phase=extract code=74"):
            self._upload_archive_with_links((("escape", "../outside"),))

    def test_absolute_link_is_rejected_with_phase(self):
        with self.assertRaisesRegex(RuntimeError, r"phase=extract code=74"):
            self._upload_archive_with_links((("absolute", "/private/target"),))

    def test_link_chain_is_rejected_as_ambiguous_with_phase(self):
        with self.assertRaisesRegex(RuntimeError, r"phase=extract code=74"):
            self._upload_archive_with_links(
                (("first", "skills/SKILL.md"), ("second", "first")),
            )

    def test_hardlink_target_is_archive_root_relative_not_link_parent_relative(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "archive.tar.gz"
            extracted = Path(directory) / "tree"
            extracted.mkdir()
            with tarfile.open(archive_path, "w:gz") as archive:
                for name, content in (
                    ("target", b"root\n"),
                    ("dir/target", b"nested\n"),
                ):
                    member = tarfile.TarInfo(name)
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
                hardlink = tarfile.TarInfo("dir/hard")
                hardlink.type = tarfile.LNKTYPE
                hardlink.linkname = "target"
                archive.addfile(hardlink)
            with patch.object(sys, "argv", ["extract", str(archive_path), str(extracted)]):
                exec(remote_cmd._RUNTIME_SOURCE_EXTRACTION_PROGRAM, {})
            self.assertEqual((extracted / "dir/hard").read_bytes(), b"root\n")
            self.assertNotEqual((extracted / "dir/hard").read_bytes(),
                                (extracted / "dir/target").read_bytes())

    def test_publish_parent_fsync_failure_rolls_exact_stage_back(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            source = parent / "temporary"
            target = parent / "stage"
            source.mkdir(mode=0o700)
            (source / "receipt.json").write_text("bound")
            real_fsync = os.fsync
            calls = 0

            def fail_first_parent_fsync(fd):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("synthetic parent fsync failure")
                return real_fsync(fd)

            class FakeRenameat2:
                @staticmethod
                def renameat2(_old_fd, old, _new_fd, new, _flags):
                    os.rename(os.fsdecode(old), os.fsdecode(new))
                    return 0

            with patch.object(sys, "argv", ["publish", str(source), str(target)]), \
                    patch("ctypes.CDLL", return_value=FakeRenameat2()), \
                    patch("os.fsync", side_effect=fail_first_parent_fsync), \
                    self.assertRaisesRegex(SystemExit, "74"):
                exec(remote_cmd._RUNTIME_SOURCE_PUBLISH_PROGRAM, {})
            self.assertTrue(source.is_dir())
            self.assertEqual((source / "receipt.json").read_text(), "bound")
            self.assertFalse(target.exists())

    def test_publish_75_preserves_temporary_evidence(self):
        error, entries = self._exercise_publish_failure("raise SystemExit(75)")
        self.assertIsInstance(error, remote_cmd.RemoteRuntimeSourceIndeterminate)
        self.assertIn("stage_id=.sb-src-stage-", str(error))
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].startswith(".sb-src-stage-tmp."))

    def test_publish_74_cleanup_failure_escalates_and_preserves_evidence(self):
        error, entries = self._exercise_publish_failure(
            "raise SystemExit(74)", "raise SystemExit(75)",
        )
        self.assertIsInstance(error, remote_cmd.RemoteRuntimeSourceIndeterminate)
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].startswith(".sb-src-stage-tmp."))

    @patch.object(remote_cmd, "_assert_clean_source_revision")
    @patch("subprocess.run")
    @patch.object(sr, "ssh_process")
    def test_indeterminate_publish_cleanup_has_stable_classification(
            self, ssh_process, run, _clean):
        run.return_value = _completed(returncode=0, stdout=b"archive", stderr=b"")
        ssh_process.return_value = _completed(
            returncode=75, stdout=b"",
            stderr=b"SB_RUNTIME_UPLOAD_ERROR phase=publish code=75\n",
        )
        with self.assertRaisesRegex(
                remote_cmd.RemoteRuntimeSourceIndeterminate, "inspect the remote"):
            remote_cmd._upload_runtime_source("host", source_revision=self.REVISION)

    @patch.object(remote_cmd, "_assert_clean_source_revision")
    @patch("subprocess.run")
    @patch.object(sr, "ssh_process")
    def test_negative_remote_signal_never_reports_success_code(
            self, ssh_process, run, _clean):
        run.return_value = _completed(returncode=0, stdout=b"archive", stderr=b"")
        ssh_process.return_value = _completed(returncode=-9, stdout=b"", stderr=b"")
        with self.assertRaisesRegex(RuntimeError, "phase=remote code=9"):
            remote_cmd._upload_runtime_source("host", source_revision=self.REVISION)

    @patch.object(remote_cmd, "_assert_clean_source_revision")
    @patch("subprocess.run")
    @patch.object(sr, "ssh_process")
    def test_failed_remote_stage_never_returns_activation_authority(self, ssh_process, run, _clean):
        run.return_value = _completed(returncode=0, stdout=b"archive", stderr=b"")
        ssh_process.return_value = _completed(returncode=74, stdout=b"", stderr=b"stage refused")
        with self.assertRaisesRegex(RuntimeError, "phase=remote code=74"):
            remote_cmd._upload_runtime_source("host", source_revision=self.REVISION)

    def test_failed_executable_stage_cleans_temporary_and_publishes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"; home = Path(directory) / "sandbox"
            root.mkdir(); run_test_process(("git", "init", "-q", str(root)), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.email", "test@example.test"), check=True)
            run_test_process(("git", "-C", str(root), "config", "user.name", "Test"), check=True)
            (root / "incomplete").write_text("missing required runtime")
            run_test_process(("git", "-C", str(root), "add", "."), check=True)
            run_test_process(("git", "-C", str(root), "commit", "-qm", "incomplete"), check=True)
            revision = run_test_process(("git", "-C", str(root), "rev-parse", "HEAD"),
                                        capture_output=True, text=True, check=True).stdout.strip()
            def execute_remote(_target, command, *, input_data, timeout):
                return run_test_process(("/bin/sh", "-c", command), input=input_data,
                    capture_output=True, env={"SANDBOX_HOME": str(home)}, timeout=timeout)
            with patch.object(remote_cmd, "ROOT", root), patch.object(
                    sr, "ssh_process", side_effect=execute_remote), self.assertRaises(RuntimeError):
                remote_cmd._upload_runtime_source("host", source_revision=revision)
            self.assertEqual(list(home.glob(".sb-src-stage-*")), [])

class TestInstallHandlersFailClosedOnReadinessInvalidation(unittest.TestCase):
    """Spec 063 US2: an install that cannot withdraw readiness proofs stops
    before its first remote write."""

    def test_install_handlers_abort_before_remote_writes_when_readiness_invalidation_fails(self):
        def unwritable(_name, home=None):
            raise PermissionError(13, "Permission denied")
        cases = {
            "migrate": (lambda: remote_cmd._cmd_service(types.SimpleNamespace(
                name="migrate", ssh_url="myvps", confirm=True, upload_timeout=300),
                as_json=True)),
            "provision": (lambda: remote_cmd._cmd_provision(types.SimpleNamespace(
                name="myvps", control="https", control_host="sandbox.example.com",
                confirm=True, upload_timeout=300, front_door=None), as_json=True)),
            "up": (lambda: remote_cmd._cmd_up(types.SimpleNamespace(
                name="myvps", confirm=True, upload_timeout=300), as_json=True)),
        }
        for name, call in cases.items():
            with self.subTest(handler=name), tempfile.TemporaryDirectory() as d, \
                    _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote(
                    "myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                    control_transport="https", control_host="sandbox.example.com",
                    control_url="https://sandbox.example.com", mcp_port=9174,
                    bearer_token="a" * 64)
                error = StringIO()
                with patch("sandbox.readiness.check.invalidate", unwritable), \
                     patch.object(remote_cmd.sr, "remote_mcp_service_status",
                                  return_value={"probe_state": "complete"}), \
                     patch.multiple(remote_cmd, _migrate_jobs_precheck=MagicMock(),
                                    _migrate_pin_gate=MagicMock(return_value=(False, []))), \
                     patch.object(remote_cmd, "_front_door_provision_preflight"), \
                     patch.object(remote_cmd, "_local_git_revision", return_value="f" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_read_exact_source_file", return_value=b"#!/bin/sh\n"), \
                     patch.object(remote_cmd, "_new_provision_log") as journal, \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(remote_cmd.sr, "migrate_remote_mcp_service") as migrate, \
                     patch.object(remote_cmd.sr, "start_remote_mcp_server") as start, \
                     patch.object(remote_cmd.sr, "configure_https_proxy") as proxy, \
                     patch.object(sr, "ssh_run") as ssh, \
                     redirect_stderr(error), redirect_stdout(StringIO()), \
                     self.assertRaises(SystemExit):
                    call()
                self.assertIn("readiness_invalidation_failed", error.getvalue())
                for helper in (journal, upload, migrate, start, proxy, ssh):
                    helper.assert_not_called()
                self.assertEqual(sr.get_remote("myvps").get("mcp_service"), None)


class TestCmdRemoteProvisionKeepsTokenSecret(unittest.TestCase):
    @patch("sandbox.hosting.front_door.nginx.probe", return_value={"listeners": []})
    def test_invalid_upload_timeout_refuses_before_journal_or_remote_upload(self, probe):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = types.SimpleNamespace(
                    name="myvps", control="https",
                    control_host="sandbox.example.com", confirm=True,
                    upload_timeout=True,
                )
                with patch.object(remote_cmd, "_new_provision_log") as journal, \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    remote_cmd._cmd_provision(args, as_json=True)
                probe.assert_called_once()
                journal.assert_not_called()
                upload.assert_not_called()

    def test_provision_result_omits_the_minted_token(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = MagicMock()
                args.name = "myvps"
                args.control = "https"
                args.control_host = "sandbox.example.com"
                args.confirm = True
                with patch.object(remote_cmd, "_local_git_revision", return_value="a" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_read_exact_source_file",
                                  return_value=b"#!/bin/sh\nexit 0\n"), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  return_value=_staged_source("a" * 40)) as upload, \
                     patch("subprocess.run", return_value=_completed(returncode=0)), \
                     patch.object(remote_cmd, "RUNTIME_DIR", Path(d) / "runtime"), \
                     patch.object(sr, "configure_https_proxy"), \
                     patch.object(sr, "start_remote_mcp_server") as start, \
                     patch("builtins.print") as mock_print:
                    start.return_value = {"service": sr.remote_mcp_service_record(
                        "127.0.0.1", 9174, "https://sandbox.example.com")}
                    remote_cmd._cmd_provision(args, as_json=True)
                self.assertNotIn("activate", upload.call_args.kwargs)
                self.assertEqual(start.call_args.kwargs["staged_source"], _staged_source("a" * 40))
                printed = mock_print.call_args[0][0]
                result = json.loads(printed)
                self.assertNotIn("bearer_token", result)
                self.assertNotIn("token", json.dumps(result).lower())
                self.assertEqual(result["control_transport"], "https")
                self.assertEqual(result["control_url"], "https://sandbox.example.com")
                self.assertEqual(result["provision_log"]["status"], "complete")
                journal = next((Path(d) / "runtime" / "remote-provision" / "myvps").glob("*.json"))
                self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
                events = json.loads(journal.read_text())["events"]
                self.assertEqual([event["stage"] for event in events], [
                    "started", "runtime_staging", "runtime_staged", "bootstrap_running",
                    "bootstrap_complete", "control_service_starting", "complete",
                ])

    def test_provision_can_explicitly_use_tailscale(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = MagicMock()
                args.name = "myvps"
                args.control = "tailscale"
                args.control_host = None
                args.confirm = True
                with patch.object(remote_cmd, "_local_git_revision", return_value="a" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_read_exact_source_file",
                                  return_value=b"#!/bin/sh\nexit 0\n"), \
                     patch.object(remote_cmd, "_upload_runtime_source"), \
                     patch("subprocess.run", return_value=_completed(returncode=0)) as mock_run, \
                     patch.object(remote_cmd, "RUNTIME_DIR", Path(d) / "runtime"), \
                     patch.object(sr, "resolve_tailscale_ip", return_value="100.64.1.2"), \
                     patch.object(sr, "start_remote_mcp_server") as start, \
                     patch("builtins.print") as mock_print:
                    start.return_value = {"service": sr.remote_mcp_service_record(
                        "100.64.1.2", 9174)}
                    remote_cmd._cmd_provision(args, as_json=True)
                # The bootstrap is the last command carrying the runtime
                # revision; the read-only range proposal (spec 063) follows it.
                provision_ssh_cmd = [c[0][0][-1] for c in mock_run.call_args_list
                                     if "SANDBOX_RUNTIME_REVISION=" in str(c[0][0][-1])][-1]
                self.assertIn("SANDBOX_CONTROL_TRANSPORT=tailscale", provision_ssh_cmd)
                self.assertIn("SANDBOX_DEFER_RUNTIME_ACTIVATION=1", provision_ssh_cmd)
                self.assertIn("SANDBOX_RUNTIME_REVISION=" + "a" * 40, provision_ssh_cmd)
                result = json.loads(mock_print.call_args[0][0])
                self.assertIn(result["network_range"]["state"], {"proposed", "assigned", "unknown"})
                self.assertEqual(result["control_transport"], "tailscale")
                self.assertEqual(result["control_url"], "http://100.64.1.2:9174")

    def test_https_json_provision_requires_control_host(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = MagicMock()
                args.name = "myvps"
                args.control = "https"
                args.control_host = None
                args.confirm = False
                with self.assertRaises(SystemExit):
                    remote_cmd._cmd_provision(args, as_json=True)

    def test_provision_without_confirmation_is_plan_only(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = MagicMock()
                args.name = "myvps"
                args.control = "https"
                args.control_host = "sandbox.example.com"
                args.confirm = False
                with patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch("subprocess.run") as run, patch("builtins.print") as printed:
                    remote_cmd._cmd_provision(args, as_json=True)
                upload.assert_not_called()
                run.assert_not_called()
                payload = json.loads(printed.call_args.args[0])
                self.assertEqual(payload["status"], "planned")
                self.assertFalse(payload["provisioned"])
                self.assertTrue(payload["data"]["requires_confirm"])

    @patch("sandbox.hosting.front_door.nginx.probe", return_value={"listeners": []})
    def test_failed_staging_leaves_a_redacted_owner_only_journal(self, probe):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = types.SimpleNamespace(name="myvps", control="https",
                                             control_host="sandbox.example.com", confirm=True,
                                             upload_timeout=611)
                expected_entry = sr.get_remote("myvps")
                with patch.object(remote_cmd, "RUNTIME_DIR", Path(d) / "runtime"), \
                     patch.object(remote_cmd, "_local_git_revision", return_value="a" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_read_exact_source_file",
                                  return_value=b"#!/bin/sh\nexit 0\n"), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  side_effect=RuntimeError("token=private-value staging failed")) as upload:
                    with self.assertRaises(SystemExit):
                        remote_cmd._cmd_provision(args, as_json=True)
                probe.assert_called_once()
                upload.assert_called_once_with(
                    expected_entry, source_revision="a" * 40, upload_timeout=611
                )
                journal = next((Path(d) / "runtime" / "remote-provision" / "myvps").glob("*.json"))
                payload = json.loads(journal.read_text())
                self.assertEqual(payload["status"], "failed")
                self.assertEqual(payload["events"][-1]["stage"], "runtime_staging_failed")
                self.assertNotIn("private-value", journal.read_text())
                self.assertEqual(journal.stat().st_mode & 0o777, 0o600)

    @patch("sandbox.hosting.front_door.nginx.probe", return_value={"listeners": []})
    def test_provision_preserves_indeterminate_runtime_source_code(self, probe):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = types.SimpleNamespace(
                    name="myvps", control="https",
                    control_host="sandbox.example.com", confirm=True,
                    upload_timeout=300,
                )
                failure = remote_cmd.RemoteRuntimeSourceIndeterminate(
                    "publication state requires inspection")
                error = StringIO()
                with patch.object(remote_cmd, "RUNTIME_DIR", Path(d) / "runtime"), \
                     patch.object(remote_cmd, "_local_git_revision", return_value="a" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_read_exact_source_file",
                                  return_value=b"#!/bin/sh\nexit 0\n"), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  side_effect=failure), \
                     redirect_stderr(error), self.assertRaises(SystemExit):
                    remote_cmd._cmd_provision(args, as_json=True)
                probe.assert_called_once()
                self.assertIn("remote_runtime_source_indeterminate", error.getvalue())

    def test_next_plan_surfaces_an_incomplete_previous_provision_log(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                with patch.object(remote_cmd, "RUNTIME_DIR", Path(d) / "runtime"):
                    journal = remote_cmd._new_provision_log("myvps", "https")
                    remote_cmd._record_provision_event(journal, "runtime_staged")
                    args = types.SimpleNamespace(name="myvps", control="https",
                                                 control_host="sandbox.example.com", confirm=False)
                    output = StringIO()
                    with redirect_stdout(output):
                        remote_cmd._cmd_provision(args, as_json=True)
                payload = json.loads(output.getvalue())
                self.assertEqual(payload["previous_provision_log"], {
                    "log_id": journal["log_id"], "status": "in_progress",
                    "updated_at": journal["updated_at"],
                })


class TestStartRemoteMcpServer(unittest.TestCase):
    @patch("sandbox.core._remote.ssh_run")
    def test_bound_runtime_record_is_rendered_once_and_returned_unchanged(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        staged = _staged_source(); revision = staged["runtime_revision"]
        with patch.object(sr, "_remote_mcp_runtime_revision",
                          side_effect=[revision, AssertionError("mutable recompute")]) as provider:
            applied = sr.start_remote_mcp_server(
                {"ssh": "host"}, "127.0.0.1", 9174, "z" * 64,
                source_revision="f" * 40, staged_source=staged)
        self.assertEqual(provider.call_count, 1)
        self.assertEqual(applied["service"]["runtime_revision"], revision)
        self.assertIn(f"SANDBOX_REMOTE_MCP_RUNTIME_REVISION={revision}",
                      mock_ssh_run.call_args.args[1])

    @patch("sandbox.core._remote.ssh_run")
    def test_start_remote_mcp_server_defaults_sandbox_home(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        entry = {"ssh": "ubuntu@1.2.3.4"}
        token = "z" * 64
        sr.start_remote_mcp_server(entry, "100.64.1.2", 9174, token,
                                   source_revision="f" * 40,
                                   staged_source=_staged_source())
        cmd = mock_ssh_run.call_args[0][1]
        self.assertIn("sandbox-mcp-remote.service", cmd)
        self.assertIn("EnvironmentFile=%h/.sandbox/mcp-remote.env", cmd)
        self.assertIn("SANDBOX_REMOTE_MCP_TOKEN", cmd)
        self.assertIn("rollback()", cmd)
        self.assertIn("mcp-remote-backup", cmd)
        self.assertNotIn(token, cmd)
        self.assertEqual(mock_ssh_run.call_args.kwargs["input_data"], token + "\n")

    @patch("sandbox.core._remote.ssh_run")
    def test_migration_handoff_proves_only_the_legacy_pidfile_process(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        sr.migrate_remote_mcp_service({"ssh": "ubuntu@1.2.3.4"}, "127.0.0.1", 9174, "c" * 64,
                                      "https://sandbox.example.test", confirm=True, legacy_pidfile=True,
                                      source_revision="f" * 40, staged_source=_staged_source())
        command = mock_ssh_run.call_args.args[1]
        self.assertIn("/proc/$legacy_pid/cmdline", command)
        self.assertIn("/proc/$legacy_pid/cwd", command)
        self.assertIn("sb-src (deleted)", command)
        self.assertIn("kill \"$legacy_pid\"", command)
        self.assertNotIn("pathlib.Path('/proc')", command)
        self.assertIn("SANDBOX_REMOTE_MCP_TOKEN=\"$sandbox_remote_mcp_token\"", command)
        # The build runs as the gate's prepare step, before any lock.
        import shlex as _shlex
        from sandbox.remote_runtime import releases
        prepare = _shlex.split(command)[-1]
        self.assertIn("prepare", prepare)
        self.assertIn("f" * 40, prepare)
        self.assertIn(_shlex.quote(releases.PROGRAM), prepare)
        self.assertNotIn("kill", prepare)
        self.assertIn('"mcp-install"', releases.PROGRAM)
        self.assertIn("provision_image_stage_helper.py", releases.PROGRAM)
        self.assertEqual(mock_ssh_run.call_args.kwargs["timeout"], 1200)
        # Spec 060: migrate does not enable hosting coordination; enabling
        # ships with the state conversion (T028), so a migrated production
        # remote never becomes coordination-enabled before it.
        from sandbox.hosting.coordination import program as coordination_program
        enable = coordination_program.remote_command({"action": "enable"}).rsplit(" ", 1)[1]
        self.assertNotIn(enable, command)

    @patch("sandbox.core._remote.ssh_run")
    def test_migration_refuses_to_replace_an_unproven_existing_unit(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=43)
        with self.assertRaisesRegex(RuntimeError, "ownership_unknown"):
            sr.migrate_remote_mcp_service({"ssh": "ubuntu@1.2.3.4"}, "127.0.0.1", 9174, "d" * 64,
                                          "https://sandbox.example.test", confirm=True,
                                          source_revision="f" * 40, staged_source=_staged_source())

    @patch("sandbox.core._remote.ssh_run")
    def test_gate_refusal_over_unfinished_jobs_keeps_its_code_and_job_ids(self, mock_ssh_run):
        from sandbox.remote_runtime import pins
        line = json.dumps({"jobs_gate": "blocked", "count": 1, "jobs": [
            {"job_id": "d" * 32, "kind": "server-cli", "lifecycle": "running"}]})
        mock_ssh_run.return_value = _completed(returncode=pins.JOBS_ACTIVE_EXIT, stdout=line + "\n")
        with self.assertRaises(pins.PinError) as raised:
            sr.migrate_remote_mcp_service(
                {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
                source_revision="f" * 40, staged_source=_staged_source())
        self.assertEqual(raised.exception.code, "remote_jobs_active")
        self.assertEqual([job["job_id"] for job in raised.exception.jobs], ["d" * 32])

    @patch("sandbox.core._remote.ssh_run")
    def test_install_stops_the_old_service_before_releasing_job_admission(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        sr.migrate_remote_mcp_service(
            {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
            source_revision="f" * 40, staged_source=_staged_source())
        command = mock_ssh_run.call_args.args[1]
        unit = "sandbox-mcp-remote.service"
        stop = command.index(f"! systemctl --user stop {unit} || ! release_jobs_gate; then exit 1")
        self.assertLess(stop, command.index(f"systemctl --user start {unit}"))
        self.assertNotIn(f"! systemctl --user restart {unit}", command)
        # A rollback stops whatever runs and releases before it restarts anything.
        rollback = command.index("rollback() {")
        released = command.index("release_jobs_gate || failed=1", rollback)
        self.assertLess(command.index(f"systemctl --user stop {unit}", rollback), released)
        self.assertLess(released, command.index(f"systemctl --user restart {unit}", rollback))

    @patch("sandbox.core._remote.ssh_run")
    def test_rollback_indeterminate_is_distinct_and_prior_active_restore_is_required(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=44)
        with self.assertRaisesRegex(RuntimeError, "rollback_indeterminate"):
            sr.migrate_remote_mcp_service(
                {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
                source_revision="f" * 40, staged_source=_staged_source())
        command = mock_ssh_run.call_args.args[1]
        self.assertIn("had_active=1", command)
        self.assertIn("systemctl --user restart sandbox-mcp-remote.service", command)
        self.assertIn("systemctl --user is-active --quiet sandbox-mcp-remote.service", command)
        self.assertIn("rollback || exit 44", command)
        self.assertIn('test ! -e "$backup"', command)

    def test_failure_rollback_restores_active_runtime_and_cleans_sensitive_temps(self):
        """The whole gated install runs for real on a private home in the old layout.

        A failed start after the one-time conversion puts the plain sb-src
        directory back; a rollback that cannot finish is indeterminate (44).
        """
        with patch("sandbox.core._remote.ssh_run", return_value=_completed(returncode=0)) as remote:
            sr.migrate_remote_mcp_service(
                {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
                source_revision="f" * 40, staged_source=_staged_source())
        command = remote.call_args.args[1]
        for fail_start, fail_restart, fail_restore, lost_activation, dies_later, restored_dies, expected_rc in (
                (False, False, False, False, False, False, 0), (True, False, False, False, False, False, 1),
                (True, True, False, False, False, False, 44), (True, False, True, False, False, False, 44),
                (False, False, False, True, False, False, 44), (False, False, False, False, True, False, 1),
                (True, False, False, False, False, True, 44)):
            # The migration deliberately refuses world-writable ancestors such
            # as /tmp. Model a private home, not an unsafe deployment root.
            with self.subTest(fail_start=fail_start, fail_restart=fail_restart,
                              fail_restore=fail_restore, lost_activation=lost_activation,
                              dies_later=dies_later, restored_dies=restored_dies), \
                 tempfile.TemporaryDirectory(dir=Path.home()) as directory:
                home = Path(directory).resolve(); sandbox = home / "sandbox"
                runtime = sandbox / "sb-src"; runtime.mkdir(parents=True)
                (runtime / "identity").write_text("old")
                stage = sandbox / _staged_source()["stage_name"]
                tree = stage / "tree"; (tree / "scripts").mkdir(parents=True)
                (tree / "sandbox/hermes").mkdir(parents=True)
                (tree / "identity").write_text("new")
                (tree / "sandbox/hermes/cron-catalog.json").write_text("{}")
                (tree / "sb").write_text("#!/bin/sh\nexit 0\n"); (tree / "sb").chmod(0o700)
                (tree / "scripts/provision_image_stage_helper.py").write_text("")
                # This synthetic tree stands in for the revision the stage names.
                (tree / "sandbox/services").mkdir()
                (tree / "sandbox/services/runtime_revision.py").write_text(
                    f"print({_staged_source()['runtime_revision']!r})")
                stage.chmod(0o700); tree.chmod(0o700)
                (stage / "receipt.json").write_text(_staged_source()["receipt"])
                (stage / "receipt.json").chmod(0o600)
                unit_dir = home / ".config/systemd/user"; unit_dir.mkdir(parents=True)
                unit = unit_dir / sr.REMOTE_MCP_SERVICE
                unit.write_text(sr.render_remote_mcp_unit("127.0.0.1", 9174))
                secret_dir = home / ".sandbox"; secret_dir.mkdir()
                env_file = secret_dir / "mcp-remote.env"; env_file.write_text("OLD=secret\n")
                fake_bin = home / "bin"; fake_bin.mkdir(); log = home / "systemctl.log"
                python = fake_bin / 'python3'
                python.write_text('#!' + sys.executable + '\nimport os,sys,builtins\n'
                    'if sys.argv[1:3]==["-m","venv"]:\n'
                    ' os.makedirs(sys.argv[3]+"/bin");p=sys.argv[3]+"/bin/python"\n'
                    ' open(p,"w").write("#!/bin/sh\\nexit 0\\n");os.chmod(p,0o700);raise SystemExit(0)\n'
                    'if len(sys.argv)>2 and sys.argv[1]=="-c":\n'
                    ' code=sys.argv[2];sys.argv=[sys.argv[0],*sys.argv[3:]]\n'
                    ' if os.environ.get("LOST_ACTIVATION")=="1" and "sandbox-releases" in code and sys.argv[2:3]==["activate"]:\n'
                    '  def fail_print(*args,**kwargs):raise BrokenPipeError("synthetic activation output loss")\n'
                    '  builtins.print=fail_print\n'
                    ' exec(compile(code,"<synthetic-installer>","exec"))\n'
                    'else:os.execv(sys.executable,[sys.executable,*sys.argv[1:]])\n')
                python.chmod(0o700)
                systemctl = fake_bin / "systemctl"; systemctl.write_text(
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$SYSTEMCTL_LOG\"\n"
                    "case \"$*\" in *'show --property=LoadState --property=ActiveState --value'*) "
                    "printf 'loaded\\nactive\\n';; *'restart '*) test \"${FAIL_RESTART:-0}\" = 0;; "
                    "*'--user start '*) test \"${FAIL_START:-0}\" = 0;; "
                    # The new service answers "active" twice, then is gone.
                    "*is-active*) test \"${DIES_LATER:-0}\" = 0 || grep -q 'user restart ' \"$SYSTEMCTL_LOG\" "
                    "|| test \"$(grep -c is-active \"$SYSTEMCTL_LOG\")\" -lt 3; rc=$?; "
                    # So does the restored one: two answers after its restart.
                    "test \"${RESTORED_DIES:-0}\" = 0 || ! grep -q 'user restart ' \"$SYSTEMCTL_LOG\" "
                    "|| test \"$(sed '1,/user restart /d' \"$SYSTEMCTL_LOG\" | grep -c is-active)\" -lt 3 || rc=3; "
                    "exit $rc;; *) exit 0;; esac\n")
                systemctl.chmod(0o700)
                sleep = fake_bin / "sleep"; sleep.write_text("#!/bin/sh\nexit 0\n"); sleep.chmod(0o700)
                move = fake_bin / "mv"
                move.write_text('#!/bin/sh\nif test "${FAIL_RESTORE:-0}" = 1; then '
                    'case "$1" in *.rollback.*) exit 1;; esac; fi\nexec /bin/mv "$@"\n')
                move.chmod(0o700)
                loginctl = fake_bin / "loginctl"; loginctl.write_text("#!/bin/sh\nexit 0\n"); loginctl.chmod(0o700)
                result = run_test_process(("/bin/sh", "-c", command), input=b"d" * 64 + b"\n",
                    capture_output=True, env={"HOME": str(home), "USER": "tester",
                    "PATH": f"{fake_bin}:/usr/bin:/bin", "SYSTEMCTL_LOG": str(log),
                    "FAIL_START": "1" if fail_start else "0",
                    "FAIL_RESTART": "1" if fail_restart else "0",
                    "FAIL_RESTORE": "1" if fail_restore else "0",
                    "LOST_ACTIVATION": "1" if lost_activation else "0",
                    "DIES_LATER": "1" if dies_later else "0",
                    "RESTORED_DIES": "1" if restored_dies else "0"}, timeout=60)
                self.assertEqual(result.returncode, expected_rc, result.stderr.decode(errors="replace"))
                converted = expected_rc == 0 or lost_activation
                self.assertEqual(runtime.is_symlink(), converted)
                self.assertEqual((runtime / "identity").read_text(), "new" if converted else "old")
                release = sandbox / "releases" / _staged_source()["runtime_revision"]
                self.assertTrue((release / ".release.json").is_file())
                self.assertFalse(stage.exists())
                backups = list(secret_dir.glob("mcp-remote-backup-*"))
                if expected_rc == 0:
                    self.assertEqual(os.readlink(sandbox / "current"), "releases/" + release.name)
                    self.assertTrue(os.readlink(sandbox / "previous").startswith("releases/legacy-"))
                    self.assertEqual((release / ".service-unit").read_text(), unit.read_text())
                    self.assertEqual(backups, [])
                    continue
                if not fail_restore:
                    self.assertEqual(env_file.read_text(), "OLD=secret\n")
                if expected_rc == 44:
                    self.assertEqual(len(backups), 1)
                    self.assertEqual((backups[0] / 'env').read_text(), 'OLD=secret\n')
                    self.assertEqual((backups[0] / 'unit').read_text(),
                                     sr.render_remote_mcp_unit('127.0.0.1', 9174))
                    self.assertEqual(backups[0].stat().st_mode & 0o777, 0o700)
                else:
                    self.assertEqual(backups, [])
                    self.assertFalse(os.path.lexists(sandbox / "current"))
                self.assertEqual(list(unit_dir.glob("*.rollback.*")), [])
                if fail_restore or lost_activation:
                    self.assertNotIn('restart sandbox-mcp-remote.service', log.read_text())
                    self.assertIn('stop sandbox-mcp-remote.service', log.read_text())
                else:
                    self.assertIn("restart sandbox-mcp-remote.service", log.read_text())

    @patch("sandbox.core._remote.ssh_run")
    def test_migration_refuses_invalid_source_revision_before_remote_effect(self, mock_ssh_run):
        with self.assertRaisesRegex(ValueError, "source revision"):
            sr.migrate_remote_mcp_service(
                {"ssh": "ubuntu@1.2.3.4"}, "127.0.0.1", 9174, "d" * 64,
                "https://sandbox.example.test", confirm=True,
                source_revision="not-a-revision",
            )
        mock_ssh_run.assert_not_called()

    @patch("sandbox.core._remote.ssh_run")
    def test_helper_refresh_failure_precedes_service_file_mutation(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=1, stderr="helper refresh failed")
        with self.assertRaisesRegex(RuntimeError, "could not install"):
            sr.migrate_remote_mcp_service(
                {"ssh": "ubuntu@1.2.3.4"}, "127.0.0.1", 9174, "d" * 64,
                "https://sandbox.example.test", confirm=True,
                source_revision="f" * 40,
                staged_source=_staged_source(),
            )
        import shlex as _shlex
        argv = _shlex.split(mock_ssh_run.call_args.args[1])
        inner, prepare = argv[7], argv[-1]
        # The helper and venvs are built in prepare; the switch only activates.
        self.assertIn("prepare", prepare)
        self.assertNotIn("unit_tmp=", prepare)
        self.assertNotIn("env_tmp=", prepare)
        self.assertIn("activate", inner)
        self.assertLess(inner.index("activation=$("), inner.index("unit_tmp=$(mktemp"))

    @patch("sandbox.core._remote.ssh_run")
    def test_migration_unit_preflight_requires_sandbox_marker_and_runtime_path(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        record = sr.remote_mcp_service_record("127.0.0.1", 9174, "https://sandbox.example.test")
        sr.migrate_remote_mcp_service({"ssh": "ubuntu@1.2.3.4"}, "127.0.0.1", 9174, "e" * 64,
                                      "https://sandbox.example.test", confirm=True,
                                      source_revision="f" * 40, staged_source=_staged_source())
        command = mock_ssh_run.call_args.args[1]
        self.assertIn("WorkingDirectory=%h/sandbox/sb-src", command)
        self.assertIn(record["ownership_marker"], command)
        self.assertIn("exit 43", command)

    @patch("sandbox.core._remote.ssh_run")
    def test_start_remote_mcp_server_passes_public_url(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        entry = {"ssh": "ubuntu@1.2.3.4"}
        sr.start_remote_mcp_server(
            entry, "127.0.0.1", 9174, "b" * 64,
            public_url="https://sandbox.example.com",
            source_revision="f" * 40,
            staged_source=_staged_source(),
        )
        cmd = mock_ssh_run.call_args[0][1]
        self.assertIn("--bind 127.0.0.1", cmd)
        self.assertIn("--public-url https://sandbox.example.com", cmd)
        self.assertIn("Restart=on-failure", cmd)
        self.assertIn("StartLimitBurst=5", cmd)
        self.assertIn("systemctl --user reset-failed sandbox-mcp-remote.service", cmd)
        self.assertIn("systemctl --user enable sandbox-mcp-remote.service", cmd)
        self.assertIn("systemctl --user restart sandbox-mcp-remote.service", cmd)

    @patch("sandbox.core._remote.ssh_run")
    def test_start_remote_mcp_server_timeout_is_redacted(self, mock_ssh_run):
        mock_ssh_run.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=30)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            sr.start_remote_mcp_server(
                {"ssh": "ubuntu@1.2.3.4"}, "127.0.0.1", 9174,
                "s" * 64, public_url="https://sandbox.example.com",
                source_revision="f" * 40,
                staged_source=_staged_source(),
            )


class TestRuntimeReplacementGate(unittest.TestCase):
    """Spec 061 FR-015: every install path runs under the remote pin lock.

    The gate program itself runs for real in tests/test_remote_runtime_pins.py.
    """

    def _install(self, **kwargs):
        return sr.migrate_remote_mcp_service(
            {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
            source_revision="f" * 40, staged_source=_staged_source(), **kwargs)

    def _start(self):
        return sr.start_remote_mcp_server(
            {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64,
            source_revision="f" * 40, staged_source=_staged_source())

    @patch("sandbox.core._remote.ssh_run")
    def test_gate_refusals_are_typed_on_every_install_path(self, mock_ssh_run):
        from sandbox.remote_runtime.pins import PINS_UNACKNOWLEDGED, REPLACEMENT_IN_PROGRESS
        holder = "h-" + "7" * 16
        cases = (
            (_completed(returncode=46, stdout='{"pin_gate":"blocked","blocking":["%s"]}\n' % holder),
             PINS_UNACKNOWLEDGED),
            (_completed(returncode=45), REPLACEMENT_IN_PROGRESS),
        )
        for result, code in cases:
            for install in (self._install, self._start):
                mock_ssh_run.reset_mock()
                mock_ssh_run.return_value = result
                with self.subTest(code=code, install=install), \
                        self.assertRaisesRegex(RuntimeError, code) as caught:
                    install()
                if code == PINS_UNACKNOWLEDGED:
                    self.assertIn(holder, str(caught.exception))

    @patch("sandbox.core._remote.ssh_run")
    def test_install_command_is_gated_on_the_staged_revision_with_acknowledgments(self, mock_ssh_run):
        import base64
        import json as _json
        import shlex as _shlex
        mock_ssh_run.return_value = _completed(returncode=0)
        staged = _staged_source()
        with patch.object(sr, "_remote_mcp_runtime_revision",
                          return_value=staged["runtime_revision"]):
            sr.migrate_remote_mcp_service(
                {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
                source_revision="f" * 40, staged_source=staged,
                acknowledged_pins=["h-" + "1" * 16])
        self.assertEqual(mock_ssh_run.call_count, 1)
        argv = _shlex.split(mock_ssh_run.call_args.args[1])
        self.assertEqual(argv[:2], ["python3", "-c"])
        self.assertIn("fcntl.flock(lock, fcntl.LOCK_EX", argv[2])
        self.assertEqual(argv[4], staged["runtime_revision"])
        self.assertEqual(_json.loads(base64.b64decode(argv[5])), ["h-" + "1" * 16])
        self.assertIn("systemctl --user restart", argv[7])

    @patch("sandbox.core._remote.ssh_run")
    def test_no_controller_step_releases_the_lock_after_any_outcome(self, mock_ssh_run):
        """A lost connection (255), a timeout or an interrupt leaves the lock
        with the remote install process; nothing here may release it."""
        from sandbox.remote_runtime.pins import PinStore
        with patch.object(PinStore, "_call", side_effect=AssertionError("pin call")):
            for outcome in (_completed(returncode=255), _completed(returncode=1),
                            _completed(returncode=44),
                            subprocess.TimeoutExpired("ssh", 300), KeyboardInterrupt()):
                mock_ssh_run.reset_mock()
                if isinstance(outcome, BaseException):
                    mock_ssh_run.side_effect, mock_ssh_run.return_value = outcome, None
                else:
                    mock_ssh_run.side_effect, mock_ssh_run.return_value = None, outcome
                with self.subTest(outcome=outcome), self.assertRaises(BaseException):
                    self._install()
                self.assertEqual(mock_ssh_run.call_count, 1)


class TestInstallEntryPointsHonourPins(unittest.TestCase):
    """Sol round 2: `remote up` and provision reach the real installer, whose
    gated command the remote refuses over a binding pin (exit 46)."""

    HOLDER = "h-" + "8" * 16

    def _blocked(self, _remote, command, **_kwargs):
        self.commands.append(command)
        return _completed(returncode=46, stdout='{"pin_gate":"blocked","blocking":["%s"]}\n'
                          % self.HOLDER)

    def setUp(self):
        self.commands = []

    def test_remote_up_refuses_over_a_binding_pin_and_records_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote(
                    "myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                    control_transport="tailscale", tailscale_host="100.64.0.9",
                    control_url="http://100.64.0.9:9174", mcp_port=9174,
                    bearer_token="a" * 64)
                args = types.SimpleNamespace(name="myvps", confirm=True, upload_timeout=300)
                error = StringIO()
                with patch.object(remote_cmd.sr, "remote_mcp_service_status",
                                  return_value={"probe_state": "complete"}), \
                     patch.object(remote_cmd, "_local_git_revision", return_value="f" * 40), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  return_value=_staged_source()), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(sr, "ssh_run", side_effect=self._blocked), \
                     redirect_stderr(error), self.assertRaises(SystemExit):
                    remote_cmd._cmd_up(args, as_json=True)
                self.assertIn("remote_runtime_pins_unacknowledged", error.getvalue())
                self.assertIn(self.HOLDER, error.getvalue())
                self.assertNotIn("mcp_service", sr.get_remote("myvps"))
        self.assertEqual(len(self.commands), 1)
        self.assertTrue(self.commands[0].startswith("python3 -c "))

    def test_provision_refuses_over_a_binding_pin(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4")
                args = types.SimpleNamespace(
                    name="myvps", control="https", control_host="sandbox.example.com",
                    confirm=True, upload_timeout=300)
                error = StringIO()
                with patch.object(remote_cmd, "_local_git_revision", return_value="a" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_read_exact_source_file",
                                  return_value=b"#!/bin/sh\nexit 0\n"), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  return_value=_staged_source("a" * 40)), \
                     patch("subprocess.run", return_value=_completed(returncode=0)), \
                     patch.object(remote_cmd, "RUNTIME_DIR", Path(d) / "runtime"), \
                     patch.object(sr, "configure_https_proxy"), \
                     patch.object(sr, "ssh_run", side_effect=self._blocked), \
                     redirect_stderr(error), redirect_stdout(StringIO()), \
                     self.assertRaises(SystemExit):
                    remote_cmd._cmd_provision(args, as_json=True)
                self.assertIn("remote_runtime_pins_unacknowledged", error.getvalue())
                self.assertFalse(sr.get_remote("myvps").get("provisioned"))
        self.assertEqual(sum(c.startswith("python3 -c ") and "fcntl.flock" in c
                             for c in self.commands), 1)


class TestRemoteDoctorChecks(unittest.TestCase):
    def test_incomplete_remote_stops_before_network_access(self):
        checks = sr.remote_doctor_checks({})
        self.assertEqual(checks, [{
            "label": "SSH configured", "ok": False,
            "hint": "register it with `./sb remote add <name> <ssh-url>`",
        }])

    def test_authenticated_mcp_route_is_checked_without_exposing_token(self):
        class Response:
            status = 405
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False

        remote = {
            "ssh": "ubuntu@example.test", "provisioned": True,
            "control_transport": "https", "control_url": "https://control.example.test",
            "bearer_token": "never-print-this",
        }
        with patch.object(sr, "check_reachable", return_value=True), \
             patch("urllib.request.OpenerDirector.open", return_value=Response()) as urlopen:
            checks = sr.remote_doctor_checks(remote)
        endpoint = next(check for check in checks if check["label"] == "MCP endpoint reachable")
        self.assertTrue(endpoint["ok"])
        self.assertEqual(urlopen.call_args.args[0].full_url, "https://control.example.test/mcp")
        self.assertNotIn("never-print-this", repr(checks))


class TestMcpHttpsTransportArguments(unittest.TestCase):
    def _run_mcp_with_fake_runtime(self, args):
        """Keep argv-construction tests independent of the optional MCP venv."""
        with tempfile.TemporaryDirectory() as directory:
            venv = Path(directory)
            (venv / "bin").mkdir()
            (venv / "bin" / "python").touch()
            with patch.object(integ_cmd, "MCP_VENV", venv), patch("os.execv") as execv:
                integ_cmd.cmd_mcp(None, args)
            return execv.call_args.args[1]

    def test_cmd_mcp_forwards_public_url_to_the_server(self):
        args = types.SimpleNamespace(
            transport="streamable-http", bind="127.0.0.1", port=9174,
            token="test-token", public_url="https://sandbox.example.com",
        )
        argv = self._run_mcp_with_fake_runtime(args)
        self.assertEqual(argv[-2:], ["--public-url", "https://sandbox.example.com"])

    def test_cmd_mcp_allows_remote_environment_token_without_argv(self):
        args = types.SimpleNamespace(
            transport="streamable-http", bind="127.0.0.1", port=9174,
            token=None, public_url=None, project_dir=None,
        )
        with patch.dict(os.environ, {"SANDBOX_REMOTE_MCP_TOKEN": "environment-secret"}):
            argv = self._run_mcp_with_fake_runtime(args)
        self.assertNotIn("--token", argv)
        self.assertNotIn("environment-secret", argv)


class TestConfigureHttpsProxy(unittest.TestCase):
    @patch("sandbox.core._remote.ssh_run")
    def test_configures_caddy_virtual_host(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        sr.configure_https_proxy({"ssh": "ubuntu@1.2.3.4"}, "sandbox.example.com", 9174)
        cmd = mock_ssh_run.call_args[0][1]
        self.assertIn("apt-get install -y caddy", cmd)
        self.assertIn("reverse_proxy 127.0.0.1:9174", cmd)
        self.assertIn("/etc/caddy/conf.d/sandbox-mcp-sandbox.example.com.caddy", cmd)
        self.assertIn("import /etc/caddy/conf.d/*.caddy", cmd)

    def test_rejects_non_hostname(self):
        with self.assertRaises(ValueError):
            sr.configure_https_proxy({"ssh": "ubuntu@1.2.3.4"}, "bad/host", 9174)

    @patch("sandbox.core._remote.ssh_run")
    def test_instance_route_bootstraps_caddy_like_control_proxy(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        sr.configure_instance_https_route(
            {"ssh": "ubuntu@1.2.3.4"}, "default-demo.sandbox.asb.bd", 8188
        )
        cmd = mock_ssh_run.call_args[0][1]
        self.assertIn("apt-get install -y caddy", cmd)
        self.assertIn("import /etc/caddy/conf.d/*.caddy", cmd)
        self.assertIn("systemctl enable --now caddy", cmd)
        self.assertIn("reverse_proxy 127.0.0.1:8188", cmd)
        self.assertIn(
            "/etc/caddy/conf.d/sandbox-instance-default-demo.sandbox.asb.bd.caddy",
            cmd,
        )
        self.assertIn("/etc/caddy/conf.d/sandbox-host-*.caddy", cmd)
        self.assertIn("use sb host apply instead", cmd)
        self.assertLess(
            cmd.index("sandbox-host-*.caddy"),
            cmd.index("sandbox-instance-default-demo.sandbox.asb.bd.caddy"),
        )

    @patch("sandbox.core._remote.ssh_run")
    def test_public_routes_deny_crawlers_by_default(self, mock_ssh_run):
        # A preview host is a real public DNS record, usually handed out with an
        # autologin token in the URL — it must never reach a search index.
        mock_ssh_run.return_value = _completed(returncode=0)
        sr.configure_instance_https_route(
            {"ssh": "ubuntu@1.2.3.4"}, "default-demo.sandbox.asb.bd", 8188
        )
        cmd = mock_ssh_run.call_args[0][1]
        self.assertIn("handle /robots.txt {", cmd)
        self.assertIn("Disallow: /", cmd)
        # The proxy sits inside its own handle so /robots.txt cannot also match it.
        self.assertLess(cmd.index("handle /robots.txt"),
                        cmd.index("reverse_proxy 127.0.0.1:8188"))

    def test_robots_allow_renders_a_bare_proxy(self):
        cmd = sr._caddy_proxy_command("demo.example.com", 8188, "sandbox-instance",
                                      robots="allow")
        self.assertNotIn("robots.txt", cmd)
        self.assertIn("reverse_proxy 127.0.0.1:8188", cmd)

    @patch("sandbox.core._remote.ssh_run")
    def test_instance_route_reports_permanent_host_ownership(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(
            returncode=65,
            stderr="hostname is managed by permanent Sandbox hosting; use sb host apply instead",
        )
        with self.assertRaisesRegex(RuntimeError, "managed by permanent Sandbox hosting"):
            sr.configure_instance_https_route(
                {"ssh": "ubuntu@1.2.3.4"}, "lenzora.dev", 8188
            )

    @patch("sandbox.core._remote.ssh_run")
    def test_removes_only_the_named_instance_route(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(returncode=0)
        sr.remove_instance_https_route(
            {"ssh": "ubuntu@1.2.3.4"}, "preview-demo.sandbox.asb.bd"
        )
        cmd = mock_ssh_run.call_args[0][1]
        self.assertIn("rm -f /etc/caddy/conf.d/sandbox-instance-preview-demo.sandbox.asb.bd.caddy", cmd)
        self.assertIn("caddy validate", cmd)


class TestRemotePreviewInstances(unittest.TestCase):
    @patch("sandbox.core._remote.ssh_run")
    def test_ensure_remote_instance_uses_new_label(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(stdout="/home/ubuntu/sandbox\n"),
            _completed(stdout='{"instance":"preview-a","wordpress_port":8123}\n'),
        ]
        result = sr.ensure_remote_instance({"ssh": "ubuntu@1.2.3.4"}, "/srv/project", "preview-a")
        self.assertEqual(result["instance"], "preview-a")
        command = mock_ssh_run.call_args_list[1].args[1]
        self.assertIn("ensure --local --project-dir /srv/project", command)
        self.assertIn("--label preview-a --create", command)
        self.assertIn("timeout --signal=TERM --kill-after=30s 300s", command)
        self.assertEqual(mock_ssh_run.call_args_list[1].kwargs["timeout"], 345)

    @patch("sandbox.core._remote.ssh_run")
    def test_reconcile_remote_instance_applies_deployed_config(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(stdout="/home/ubuntu/sandbox\n"),
            _completed(stdout='progress\n{"instance":"preview-a","wordpress_port":8123}\n'),
        ]

        result = sr.reconcile_remote_instance(
            {"ssh": "ubuntu@1.2.3.4"}, "/srv/project", "preview-a"
        )

        self.assertEqual(result["instance"], "preview-a")
        command = mock_ssh_run.call_args_list[1].args[1]
        self.assertIn("apply --project-dir /srv/project", command)
        self.assertIn("--label preview-a --json", command)
        self.assertEqual(mock_ssh_run.call_args_list[1].kwargs["timeout"], 345)

    @patch("sandbox.core._remote.ssh_run")
    def test_ensure_remote_instance_reports_timeout_once(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(stdout="/home/ubuntu/sandbox/sb\n"),
            _completed(returncode=124),
        ]
        with self.assertRaisesRegex(RuntimeError, "timed out after 300s"):
            sr.ensure_remote_instance({"ssh": "ubuntu@1.2.3.4"}, "/srv/project", "preview-a")
        self.assertEqual(mock_ssh_run.call_count, 2)

    @patch("sandbox.core._remote.delete_remote_instance")
    @patch("sandbox.core._remote.remote_sb_path", return_value="/srv/sandbox/sb")
    @patch("sandbox.core._remote.ssh_run")
    def test_partial_preview_cleanup_resolves_the_instance_by_label(self, ssh_run, _sb_path, delete):
        ssh_run.return_value = _completed(stdout=json.dumps({"ok": True, "instances": [
            {"name": "preview-a", "label": "preview-a"},
        ]}) + "\n")

        removed = sr.delete_remote_instance_for_label(
            {"ssh": "ubuntu@1.2.3.4"}, "/srv/project", "preview-a"
        )

        self.assertTrue(removed)
        self.assertIn("instances --project-dir /srv/project --json", ssh_run.call_args.args[1])
        delete.assert_called_once_with({"ssh": "ubuntu@1.2.3.4"}, "preview-a")

    @patch("sandbox.core._remote.ssh_run")
    def test_delete_remote_instance_is_scoped_to_name(self, mock_ssh_run):
        mock_ssh_run.side_effect = [_completed(stdout="/home/ubuntu/sandbox\n"), _completed(returncode=0)]
        sr.delete_remote_instance({"ssh": "ubuntu@1.2.3.4"}, "preview-a")
        self.assertIn("instance delete preview-a --yes", mock_ssh_run.call_args[0][1])


    @patch("sandbox.core._remote.remote_sb_path", return_value="/test/sb")
    @patch("sandbox.core._remote.ssh_run")
    def test_delete_accepts_a_full_compose_workspace_id(self, run, _path):
        from sandbox.runtimes.compose import ComposeAdapter
        run.return_value = _completed(returncode=0)
        for family in ("sbproof1227-audit1227", "a" * 38):
            name = ComposeAdapter._runtime_id("/test/" + family + "-workspace-" + "a" * 14,
                                              "default", set())
            self.assertGreater(len(name), 31)
            sr.delete_remote_instance({}, name)
            self.assertEqual(shlex.split(run.call_args.args[1]),
                             ["/test/sb", "instance", "delete", name, "--yes", "--local"])
        for invalid in ("a" * 64, "a" * 31 + "_", "a/b", "-flag", "a;id", "a\n", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                sr.delete_remote_instance({}, invalid)
        self.assertEqual(run.call_count, 2)


class TestStopRemoteMcpServer(unittest.TestCase):
    @patch("sandbox.core._remote.ssh_run")
    def test_stop_targets_only_the_proven_service_unit(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(stdout=(
                "enabled=enabled\nactive=active\npid=123\nlinger=yes\nownership=proven\n"
                "pid_ownership=proven\nlistener=expected\nauth=ok\n"
                "probe_state=complete\nprobe_error=none\n")),
            _completed(returncode=0),
        ]
        remote = {"ssh": "ubuntu@1.2.3.4", "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174)}
        sr.stop_remote_mcp_server(remote)
        cmd = mock_ssh_run.call_args_list[1].args[1]
        self.assertEqual(cmd, "systemctl --user stop sandbox-mcp-remote.service")
        self.assertNotIn("/proc", cmd)
        self.assertNotIn("--token", cmd)

    @patch("sandbox.core._remote.ssh_run")
    def test_stop_refuses_unproven_ownership(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(stdout=(
            "enabled=not-found\nactive=inactive\npid=0\nlinger=no\n"
            "probe_state=complete\nprobe_error=none\n"))
        with self.assertRaisesRegex(RuntimeError, "ownership_unknown"):
            sr.stop_remote_mcp_server({"ssh": "ubuntu@1.2.3.4"})
        self.assertEqual(mock_ssh_run.call_count, 1)

    @patch("sandbox.core._remote.ssh_run")
    def test_stop_reports_probe_timeout_without_attempting_mutation(self, mock_ssh_run):
        mock_ssh_run.side_effect = subprocess.TimeoutExpired("ssh", 18)
        with self.assertRaisesRegex(RuntimeError, "remote_service_probe_timeout"):
            sr.stop_remote_mcp_server({"ssh": "ubuntu@1.2.3.4"})
        self.assertEqual(mock_ssh_run.call_count, 1)


class TestRemoteMcpServiceStatus(unittest.TestCase):
    @staticmethod
    def _complete_probe_output(stdout):
        if "probe_state=" in stdout:
            return stdout
        return f"{stdout.rstrip()}\nprobe_state=complete\nprobe_error=none\n"

    def test_runtime_revision_sources_ignore_appledouble_sidecars(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "VERSION").write_text("1.0\n")
            (root / "sb").write_text("#!/bin/sh\n")
            (root / "sandbox").mkdir()
            (root / "sandbox" / "good.py").write_text("value = 1\n")
            (root / "sandbox" / "._sidecar.py").write_bytes(b"resource-fork")
            relative = {
                source.relative_to(root).as_posix()
                for source in sr._remote_mcp_revision_sources(root)
            }
            self.assertIn("sandbox/good.py", relative)
            self.assertNotIn("sandbox/._sidecar.py", relative)

    def test_runtime_revision_covers_the_shipped_cli_and_mcp_surface(self):
        root = Path(sr.__file__).resolve().parents[2]
        relative = {
            source.relative_to(root).as_posix()
            for source in sr._remote_mcp_revision_sources(root)
        }
        self.assertIn("VERSION", relative)
        self.assertIn("sb", relative)
        self.assertIn("sandbox/commands/jobs_runtime.py", relative)
        self.assertIn("sandbox/workspaces/repository.py", relative)
        self.assertIn("scripts/provision_ci_cleanup_broker.py", relative)
        self.assertIn("mcp/wp-server/server.py", relative)
        self.assertFalse(any(".venv" in source for source in relative))

    @patch("sandbox.core._remote.ssh_run")
    def test_status_proves_unit_metadata_listener_and_authenticated_route(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(
            stdout=self._complete_probe_output(
                "enabled=enabled\nactive=active\npid=7\nlinger=yes\nownership=proven\n"
                "pid_ownership=proven\nlistener=expected\nauth=ok\nlegacy_pidfile=present\n"))
        record = sr.remote_mcp_service_record("127.0.0.1", 9174, "https://sandbox.example.test")
        status = sr.remote_mcp_service_status({"ssh": "ubuntu@1.2.3.4", "mcp_service": record})
        self.assertEqual(status["ownership"], "proven")
        self.assertEqual(status["pid_ownership"], "proven")
        self.assertTrue(status["listener_expected"])
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["legacy_pidfile"], "present")
        command = mock_ssh_run.call_args.args[1]
        self.assertIn("SANDBOX_REMOTE_MCP_RUNTIME_REVISION", command)
        self.assertEqual(len(record["runtime_revision"]), 24)
        self.assertIn("grep -Fq -- '--bind 127.0.0.1 --port 9174'", command)
        self.assertIn("ss -H -ltn", command)
        self.assertIn("ControlGroup", command)
        self.assertIn("/proc/$pid/cgroup", command)
        self.assertIn("urllib.request", command)
        self.assertIn("timeout --signal=TERM --kill-after=1s 2s systemctl --user is-enabled", command)
        self.assertIn("timeout --signal=TERM --kill-after=1s 3s systemctl --user show", command)
        self.assertIn("timeout --signal=TERM --kill-after=1s 2s loginctl show-user", command)
        self.assertIn("response.status in (200,204,400,405,406)", command)
        self.assertIn("exc.code in (200,204,400,405,406)", command)
        self.assertNotIn(". $HOME/.sandbox/mcp-remote.env", command)
        self.assertNotIn("bearer_token", command)

    @patch("sandbox.core._remote.ssh_run")
    def test_status_returns_typed_unavailable_on_nonzero_ssh(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(
            returncode=255, stderr="private remote path and credential diagnostic",
        )
        status = sr.remote_mcp_service_status({
            "ssh": "registered-target",
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174),
        })
        self.assertEqual(status["probe_state"], "unavailable")
        self.assertEqual(status["probe_error"], "remote_service_probe_transport_failed")
        self.assertEqual(status["ownership"], "unknown")
        self.assertNotIn("private remote path", json.dumps(status))
        self.assertNotIn("credential diagnostic", json.dumps(status))
        self.assertNotIn("registered-target", json.dumps(status))

    @patch("sandbox.core._remote.ssh_run")
    def test_status_returns_typed_unavailable_on_ssh_timeout(self, mock_ssh_run):
        mock_ssh_run.side_effect = subprocess.TimeoutExpired(
            cmd=["ssh", "registered-target"], timeout=18,
            output="enabled=enabled\n",
        )
        status = sr.remote_mcp_service_status({
            "ssh": "registered-target",
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174),
        })
        self.assertEqual(status["probe_state"], "unavailable")
        self.assertEqual(status["probe_error"], "remote_service_probe_timeout")
        self.assertEqual(status["ownership"], "unknown")
        self.assertNotIn("registered-target", json.dumps(status))

    @patch("sandbox.core._remote.ssh_run")
    def test_status_keeps_partial_systemd_timeout_distinct_from_missing_service(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(stdout=(
            "enabled=unknown\nactive=unknown\npid=unknown\nlinger=yes\n"
            "probe_state=partial\nprobe_error=systemctl_probe_timeout\n"
            "ownership=ambiguous\nremote_revision=unavailable\n"
        ))
        status = sr.remote_mcp_service_status({
            "ssh": "registered-target",
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174),
        })
        self.assertEqual(status["probe_state"], "partial")
        self.assertEqual(status["probe_error"], "systemctl_probe_timeout")
        self.assertEqual(status["ownership"], "unknown")
        self.assertEqual(status["runtime_revision_state"], "unavailable")

    @patch("sandbox.core._remote.ssh_run")
    def test_status_rejects_malformed_probe_state_and_error_output(self, mock_ssh_run):
        remote = {
            "ssh": "registered-target",
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174),
        }
        mock_ssh_run.return_value = _completed(stdout="enabled=enabled\n")
        missing_state = sr.remote_mcp_service_status(remote)
        self.assertEqual(missing_state["probe_state"], "unavailable")
        self.assertEqual(missing_state["probe_error"], "remote_service_probe_output_invalid")

        mock_ssh_run.return_value = _completed(stdout=(
            "probe_state=partial\nprobe_error=token=private-value\n"
        ))
        invalid_error = sr.remote_mcp_service_status(remote)
        self.assertEqual(invalid_error["probe_state"], "partial")
        self.assertEqual(invalid_error["probe_error"], "remote_service_probe_unavailable")
        self.assertNotIn("private-value", json.dumps(invalid_error))

    @patch("sandbox.core._remote.ssh_run")
    def test_status_reports_matching_local_and_installed_runtime_revisions(self, mock_ssh_run):
        local_revision = sr._remote_mcp_runtime_revision()
        mock_ssh_run.return_value = _completed(
            stdout=self._complete_probe_output(
                f"enabled=enabled\nactive=active\nremote_revision={local_revision}\n")
        )
        status = sr.remote_mcp_service_status({
            "ssh": "registered-target",
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174),
        })
        self.assertEqual(status["local_runtime_revision"], local_revision)
        self.assertEqual(status["installed_runtime_revision"], local_revision)
        self.assertEqual(status["runtime_revision_state"], "match")
        self.assertNotIn("registered-target", json.dumps(status))

    @patch("sandbox.core._remote.ssh_run")
    def test_status_embedded_probe_extracts_hash_after_full_environment_prefix(self, mock_ssh_run):
        local_revision = sr._remote_mcp_runtime_revision()
        remote = {
            "ssh": "registered-target",
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174),
        }
        with tempfile.TemporaryDirectory() as temporary:
            unit = Path(temporary) / "sandbox-mcp-remote.service"
            unit.write_text(
                "[Service]\n"
                f"Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION={local_revision}\n"
            )
            # Capture the exact embedded parser from the generated SSH command,
            # execute it against a realistic unit file, then feed its bounded
            # output through the normal status parser.
            mock_ssh_run.return_value = _completed()
            sr.remote_mcp_service_status(remote)
            command = mock_ssh_run.call_args.args[1]
            parser = shlex.split(command)[shlex.split(command).index("-c") + 1]
            probe = run_test_process(
                [sys.executable, "-c", parser, str(unit)],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(probe.stdout.strip(),
                             f"remote_revision={local_revision}\nremote_protocol=none")
            mock_ssh_run.return_value = _completed(
                stdout=self._complete_probe_output(
                    f"enabled=enabled\nactive=active\n{probe.stdout}")
            )
            status = sr.remote_mcp_service_status(remote)
            # A unit written before spec 061 declares no protocol: exact only.
            self.assertEqual(status["compatibility"]["state"], "exact_only")
            self.assertIsNone(status["control_protocol"]["installed"])
            unit.write_text(
                "[Service]\n"
                f"Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION={local_revision}\n"
                f"{sr._control_protocol_unit_line()}\n"
            )
            declared = run_test_process(
                [sys.executable, "-c", parser, str(unit)],
                capture_output=True, text=True, check=True,
            )
            mock_ssh_run.return_value = _completed(
                stdout=self._complete_probe_output(
                    f"enabled=enabled\nactive=active\n{declared.stdout}")
            )
            declared_status = sr.remote_mcp_service_status(remote)
        self.assertEqual(status["installed_runtime_revision"], local_revision)
        self.assertEqual(status["runtime_revision_state"], "match")
        self.assertEqual(declared_status["compatibility"]["state"], "compatible")
        self.assertTrue(declared_status["compatibility"]["ok"])
        self.assertEqual(declared_status["control_protocol"]["installed"],
                         declared_status["control_protocol"]["local"])

    @patch("sandbox.core._remote.ssh_run")
    def test_status_reports_mismatching_runtime_revisions_without_reclassifying_ownership(self, mock_ssh_run):
        local_revision = "a" * 24
        installed_revision = "b" * 24
        mock_ssh_run.return_value = _completed(
            stdout=self._complete_probe_output(
                f"enabled=enabled\nactive=inactive\nownership=proven\nremote_revision={installed_revision}\n")
        )
        with patch.object(sr, "_remote_mcp_runtime_revision", return_value=local_revision):
            record = sr.remote_mcp_service_record("127.0.0.1", 9174)
            status = sr.remote_mcp_service_status({"ssh": "registered-target", "mcp_service": record})
        self.assertEqual(status["ownership"], "proven")
        self.assertEqual(status["local_runtime_revision"], local_revision)
        self.assertEqual(status["installed_runtime_revision"], installed_revision)
        self.assertEqual(status["runtime_revision_state"], "mismatch")

    @patch("sandbox.core._remote.ssh_run")
    def test_status_distinguishes_unavailable_and_malformed_runtime_revision_evidence(self, mock_ssh_run):
        remote = {"ssh": "registered-target", "mcp_service": {}}
        mock_ssh_run.return_value = _completed(stdout=self._complete_probe_output(
            "enabled=not-found\nremote_revision=unavailable\n"))
        unavailable = sr.remote_mcp_service_status(remote)
        self.assertIsNone(unavailable["installed_runtime_revision"])
        self.assertEqual(unavailable["runtime_revision_state"], "unavailable")

        mock_ssh_run.return_value = _completed(stdout=self._complete_probe_output(
            "enabled=enabled\nremote_revision=unknown\n"))
        unknown = sr.remote_mcp_service_status(remote)
        self.assertIsNone(unknown["installed_runtime_revision"])
        self.assertEqual(unknown["runtime_revision_state"], "unknown")

    @patch("sandbox.core._remote.ssh_run")
    def test_status_rejects_non_hash_remote_revision_values(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(
            stdout=self._complete_probe_output(
                "enabled=enabled\nremote_revision=not-a-revision\n")
        )
        status = sr.remote_mcp_service_status({"ssh": "registered-target", "mcp_service": {}})
        self.assertIsNone(status["installed_runtime_revision"])
        self.assertEqual(status["runtime_revision_state"], "unknown")
        self.assertNotIn("not-a-revision", json.dumps(status))


class TestRemoteDockerPool(unittest.TestCase):
    def _run_transaction(self, root: Path, *, systemctl_ok: bool = True):
        binary = root / "bin"
        binary.mkdir()
        scripts = {
            "docker": '''import json, sys
args = sys.argv[1:]
if args[:2] == ["ps", "-q"]: print("container-one")
elif args[:2] == ["network", "ls"]: print("network-one")
elif args[:2] == ["network", "inspect"]:
    print(json.dumps([{"Id":"a" * 64,"Options":{"com.docker.network.bridge.name":"docker-test"}}]))
elif args and args[0] == "inspect": print("no")
raise SystemExit(0)
''',
            "ip": '''print("[]")
''',
            "dockerd": '''import json, sys
path = sys.argv[sys.argv.index("--config-file") + 1]
json.load(open(path))
''',
            "systemctl": "raise SystemExit(%d)\n" % (
                0 if systemctl_ok else 1),
        }
        for name, source in scripts.items():
            target = binary / name
            target.write_text(python_script(source))
            target.chmod(0o755)
        config = root / "daemon.json"
        config.write_text('{"log-driver":"json-file"}\n')
        config.chmod(0o600)
        source = sr._remote_docker_pool_program(
            confirm=True, plan_digest=sr.docker_pool_plan_digest([], 1))
        source = source.replace(
            'pathlib.Path("/etc/docker/daemon.json")', f'pathlib.Path({str(config)!r})')
        source = source.replace(
            'pathlib.Path("/run/lock/sandbox-docker-pool.lock")',
            f'pathlib.Path({str(root / "transaction.lock")!r})')
        env = dict(synthetic_environment())
        env["PATH"] = str(binary) + os.pathsep + env.get("PATH", "")
        # The timeout only ends a hung program; no assertion depends on it.
        result = run_test_process(
            [sys.executable, "-c", source], text=True, capture_output=True,
            env=env, check=False)
        return result, config

    def test_fixed_transaction_program_compiles_and_has_rollback_recovery(self):
        source = sr._remote_docker_pool_program(confirm=True)
        compile(source, "<remote-docker-pool>", "exec")
        self.assertIn('"172.16.0.0/12"', source)
        self.assertIn('"10.201.0.0/16"', source)
        self.assertIn('"10.202.0.0/16"', source)
        self.assertIn('"size": 24', source)
        self.assertIn("dockerd", source)
        self.assertIn("rollback_attempted", source)
        self.assertIn("docker\", \"start", source)

    @patch("sandbox.core._remote.ssh_run")
    def test_plan_uses_registered_remote_and_returns_bounded_counts(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(stdout=json.dumps({
            "ok": True, "status": "planned", "requires_confirm": True,
            "network_count": 31, "running_container_count": 74,
            "restart_policy_none_count": 3,
            "current_pools_configured": False, "current_pool_count": 0,
            "current_pools_digest": "sha256:" + "a" * 64,
            "desired_pools": list(sr.REMOTE_DOCKER_ADDRESS_POOLS),
            "subnet_capacity": 4608, "subnet_capacity_total": 4608,
            "subnet_capacity_allocated": 0, "subnet_capacity_status": "complete",
            "restart_required": True,
            "route_overlap_count": 0, "apply_safe": True,
            "other_running_containers": 74, "plan_digest": "f" * 16,
        }))
        result = sr.remote_docker_pool(
            {"ssh": "registered-target"}, confirm=False)
        self.assertEqual(result["network_count"], 31)
        command = mock_ssh_run.call_args.args[1]
        self.assertIn("sudo -n python3", command)
        self.assertNotIn("registered-target", command)

    @patch("sandbox.core._remote.ssh_run")
    def test_structured_apply_failure_is_preserved(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(
            returncode=3,
            stdout=json.dumps({
                "ok": False, "code": "docker_pool_apply_failed",
                "status": "failed", "message": "unsafe remote detail",
                "rollback_attempted": True, "rollback_succeeded": True,
                "containers_missing": 0,
            }),
        )
        result = sr.remote_docker_pool(
            {"ssh": "registered-target"}, confirm=True, plan_digest="a" * 16)
        self.assertFalse(result["ok"])
        self.assertTrue(result["rollback_attempted"])
        self.assertEqual(result["message"], "Docker pool update failed")

    @patch("sandbox.core._remote.ssh_run")
    def test_docker_pool_timeout_hides_encoded_transaction_command(self, mock_ssh_run):
        encoded = "c2Vuc2l0aXZlLXRyYW5zYWN0aW9u"
        mock_ssh_run.side_effect = subprocess.TimeoutExpired(
            ["ssh", "remote", "-c", encoded], 300,
        )
        with self.assertRaisesRegex(RuntimeError, "outcome is unknown") as caught:
            sr.remote_docker_pool({"ssh": "registered-target"}, confirm=True,
                                  plan_digest="a" * 16)
        self.assertNotIn(encoded, str(caught.exception))

    @patch("sandbox.core._remote.ssh_run")
    def test_remote_response_rejects_unexpected_fields(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(stdout=json.dumps({
            "ok": True, "status": "planned", "secret": "must-not-pass",
        }))
        with self.assertRaisesRegex(RuntimeError, "unexpected fields"):
            sr.remote_docker_pool({"ssh": "registered-target"})

    @patch("sandbox.core._remote.ssh_run")
    def test_remote_response_rejects_false_complete_receipt(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(stdout=json.dumps({
            "ok": True, "status": "complete",
        }))
        with self.assertRaisesRegex(RuntimeError, "incomplete evidence"):
            sr.remote_docker_pool({"ssh": "registered-target"}, confirm=True,
                                  plan_digest="a" * 16)

    @patch("sandbox.core._remote.ssh_run")
    def test_recovery_plan_requires_exact_bounded_evidence(self, mock_ssh_run):
        mock_ssh_run.return_value = _completed(stdout=json.dumps({
            "ok": True, "status": "recovery_planned", "requires_confirm": True,
            "recovery_candidate_count": 20, "recovery_window_seconds": 180,
            "recovery_expected_count": 72, "recovery_evidence_count": 72,
            "recovery_removed_count": 0,
        }))
        result = sr.remote_docker_pool(
            {"ssh": "registered-target"}, recover_interrupted=True,
            expected_running=72)
        self.assertEqual(result["recovery_candidate_count"], 20)
        decoded_command = mock_ssh_run.call_args.args[1]
        self.assertIn("sudo -n python3", decoded_command)

    def test_transaction_validates_then_applies_and_preserves_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, config = self._run_transaction(Path(temporary))
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "complete")
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                json.loads(config.read_text())["default-address-pools"],
                list(sr.REMOTE_DOCKER_ADDRESS_POOLS),
            )
            self.assertNotIn("log-driver", payload)
            self.assertEqual(len(list(config.parent.glob("daemon.json.bak-*"))), 1)

    def test_failed_restart_atomically_restores_original_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, config = self._run_transaction(
                Path(temporary), systemctl_ok=False)
            self.assertEqual(result.returncode, 3, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["code"], "docker_pool_apply_failed")
            self.assertEqual(json.loads(config.read_text()), {"log-driver": "json-file"})
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)


class TestRemoteDomainInventory(unittest.TestCase):
    @patch("sandbox.core._remote.ssh_run")
    def test_inventory_is_bounded_and_secret_free(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(stdout="/home/alim/sandbox\n"),
            _completed(stdout=json.dumps({
                "ok": True, "count": 1, "domains": [{
                    "domain": "example.com", "owners": ["site-production"],
                    "sources": ["instance_registry", "caddy_route"],
                    "statuses": ["ready"],
                }],
            })),
        ]
        result = sr.remote_domain_inventory({
            "ssh": "registered-target", "sb_path": "/home/alim/sandbox/sb-src/sb",
        })
        self.assertEqual(result["domains"][0]["domain"], "example.com")
        command = mock_ssh_run.call_args_list[1].args[1]
        self.assertIn("sudo -n python3", command)
        self.assertNotIn("registered-target", command)

    @patch("sandbox.core._remote.ssh_run")
    def test_inventory_rejects_unknown_fields(self, mock_ssh_run):
        mock_ssh_run.side_effect = [
            _completed(stdout="/home/alim/sandbox\n"),
            _completed(stdout=json.dumps({
                "ok": True, "count": 0, "domains": [], "secret": "no",
            })),
        ]
        with self.assertRaisesRegex(RuntimeError, "invalid envelope"):
            sr.remote_domain_inventory({
                "ssh": "registered-target", "sb_path": "/home/alim/sandbox/sb-src/sb",
            })

    @patch("sandbox.core._remote.remote_mcp_service_status")
    @patch("sandbox.core._remote.check_reachable", return_value=True)
    @patch("urllib.request.build_opener")
    def test_doctor_includes_owned_service_recovery_evidence(self, opener, reachable, status):
        class Response:
            status = 405
            def __enter__(self): return self
            def __exit__(self, *_): return False
        opener.return_value.open.return_value = Response()
        status.return_value = {"ownership": "proven", "enabled": True, "active": True,
                               "linger": True, "listener_expected": True, "authenticated": True}
        checks = sr.remote_doctor_checks({
            "ssh": "ubuntu@example.test", "provisioned": True,
            "control_transport": "https", "control_url": "https://control.example.test",
            "bearer_token": "a" * 64,
            "mcp_service": sr.remote_mcp_service_record("127.0.0.1", 9174, "https://control.example.test"),
        })
        self.assertTrue(all(item["ok"] for item in checks))
        self.assertIn("MCP reboot recovery", [item["label"] for item in checks])

    @patch("sandbox.core._remote.remote_mcp_service_status")
    @patch("sandbox.core._remote.check_reachable", return_value=True)
    @patch("urllib.request.build_opener")
    def test_doctor_reports_typed_incomplete_service_probe(self, opener, reachable, status):
        class Response:
            status = 405
            def __enter__(self): return self
            def __exit__(self, *_): return False
        opener.return_value.open.return_value = Response()
        status.return_value = {
            "probe_state": "partial", "probe_error": "systemctl_probe_timeout",
            "ownership": "unknown",
        }
        checks = sr.remote_doctor_checks({
            "ssh": "ubuntu@example.test", "provisioned": True,
            "control_transport": "https", "control_url": "https://control.example.test",
            "bearer_token": "a" * 64,
            "mcp_service": sr.remote_mcp_service_record(
                "127.0.0.1", 9174, "https://control.example.test",
            ),
        })
        service_check = next(item for item in checks
                             if item["label"] == "MCP service status")
        self.assertFalse(service_check["ok"])
        self.assertIn("systemctl_probe_timeout", service_check["hint"])
        self.assertNotIn("MCP service ownership", [item["label"] for item in checks])


class _NoPins:
    """Stand-in for the remote pin store: no pins, no SSH (spec 061)."""

    def __init__(self, *_args, **_kwargs):
        pass

    def list(self):
        return []

    def break_pins(self, holders, _by):
        return list(holders)


class TestRemoteServiceCommand(unittest.TestCase):
    def setUp(self):
        pins = patch("sandbox.remote_runtime.pins.PinStore", _NoPins)
        pins.start()
        self.addCleanup(pins.stop)

    def test_status_transport_failure_is_degraded_and_nonzero(self):
        args = types.SimpleNamespace(name="status", ssh_url="myvps", confirm=False)
        status = {
            "probe_state": "unavailable",
            "probe_error": "remote_service_probe_transport_failed",
            "ownership": "unknown",
        }
        with patch.object(remote_cmd.sr, "get_remote", return_value={"ssh": "registered-target"}), \
             patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value=status), \
             redirect_stdout(StringIO()) as output, self.assertRaises(SystemExit) as raised:
            remote_cmd._cmd_service(args, as_json=True)
        self.assertEqual(raised.exception.code, 1)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["error"]["code"], "remote_service_probe_transport_failed")

    def test_cleanup_broker_mismatch_points_at_the_installed_source_first(self):
        """The exact match stays (root install); the remedy no longer says
        only "migrate", which replaces every controller's runtime (244fbbaa)."""
        args = types.SimpleNamespace(name="cleanup-broker", ssh_url="myvps", confirm=True)
        commit = "c" * 40
        # A name equal to its SSH host would be redacted, so it becomes <remote>.
        for ssh, shown in (("registered-target", "myvps"), ("deploy@myvps", "<remote>")):
            for source, expected in ((commit, f"Sandbox checkout at commit {commit}"),
                                     (None, f"`sb remote service status {shown} --json`")):
                status = {"probe_state": "complete", "ownership": "proven",
                          "runtime_revision_state": "mismatch",
                          "installed_source_revision": source}
                with self.subTest(ssh=ssh, source=source), \
                        patch.object(remote_cmd.sr, "get_remote", return_value={"ssh": ssh}), \
                        patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value=status), \
                        patch.object(remote_cmd.sr, "ssh_run",
                                     side_effect=AssertionError("nothing is installed")), \
                        redirect_stdout(StringIO()) as output, \
                        self.assertRaises(SystemExit) as exited:
                    remote_cmd._cmd_service(args, as_json=True)
                # A refusal in JSON mode exits non-zero, so scripts see it.
                self.assertEqual(exited.exception.code, 1)
                payload = json.loads(output.getvalue())
                self.assertFalse(payload["ok"])
                message = payload["error"]["message"]
                self.assertIn(expected, message)
                self.assertIn(f"`sb remote service migrate {shown} --confirm --json`", message)
                self.assertNotIn("redacted", message)
                self.assertLess(message.index(expected), message.index("Migrating"))

    def test_confirmed_migration_refuses_incomplete_probe_before_upload(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote(
                    "myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                    control_transport="https", control_url="https://sandbox.example.test",
                    mcp_port=9174, bearer_token="a" * 64,
                )
                args = types.SimpleNamespace(
                    name="migrate", ssh_url="myvps", confirm=True, upload_timeout=300,
                )
                incomplete = {
                    "probe_state": "partial", "probe_error": "systemctl_probe_timeout",
                    "ownership": "unknown",
                }
                with patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value=incomplete), \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(remote_cmd.sr, "migrate_remote_mcp_service") as migrate, \
                     redirect_stdout(StringIO()) as output, \
                     self.assertRaises(SystemExit) as raised:
                    remote_cmd._cmd_service(args, as_json=True)
                self.assertEqual(raised.exception.code, 1)
                upload.assert_not_called()
                migrate.assert_not_called()
                payload = json.loads(output.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "systemctl_probe_timeout")

    def test_invalid_migration_upload_timeout_refuses_before_upload_or_migration(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote(
                    "myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                    control_transport="https",
                    control_url="https://sandbox.example.test", mcp_port=9174,
                    bearer_token="a" * 64,
                )
                args = types.SimpleNamespace(
                    name="migrate", ssh_url="myvps", confirm=True,
                    upload_timeout=7201,
                )
                with patch.object(
                        remote_cmd.sr, "remote_mcp_service_status",
                        return_value={"legacy_pidfile": "absent"}), \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(remote_cmd.sr, "migrate_remote_mcp_service") as migrate, \
                     redirect_stdout(StringIO()) as output, \
                     self.assertRaises(SystemExit) as raised:
                    remote_cmd._cmd_service(args, as_json=True)
                self.assertEqual(raised.exception.code, 1)
                upload.assert_not_called()
                migrate.assert_not_called()
                payload = json.loads(output.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "remote_service_failed")

    def test_single_remote_name_defaults_to_read_only_status(self):
        args = types.SimpleNamespace(name="myvps", ssh_url=None, confirm=False)
        status = {"ownership": "proven", "active": True}
        with patch.object(remote_cmd.sr, "get_remote", return_value={"ssh": "ubuntu@1.2.3.4"}), \
                patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value=status) as probe, \
                redirect_stdout(StringIO()) as output:
            remote_cmd._cmd_service(args, as_json=True)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["status"], "observed")
        self.assertEqual(payload["data"], status)
        probe.assert_called_once()

    def test_status_json_passes_through_secret_safe_revision_evidence(self):
        args = types.SimpleNamespace(name="status", ssh_url="myvps", confirm=False)
        status = {
            "local_runtime_revision": "a" * 24,
            "installed_runtime_revision": "a" * 24,
            "runtime_revision_state": "match",
        }
        with patch.object(remote_cmd.sr, "get_remote", return_value={
            "ssh": "ubuntu@1.2.3.4", "bearer_token": "secret-token",
        }), patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value=status), \
                redirect_stdout(StringIO()) as output:
            remote_cmd._cmd_service(args, as_json=True)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["data"], status)
        self.assertNotIn("secret-token", output.getvalue())

    def test_diagnostics_rejects_ssh_before_remote_lookup(self):
        args = types.SimpleNamespace(name="diagnostics", ssh_url="myvps", confirm=False, ssh=True)
        with patch.object(remote_cmd.sr, "get_remote") as lookup, \
                redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
            remote_cmd._cmd_service(args, as_json=True)
        lookup.assert_not_called()
        self.assertIn("no longer supported", error.getvalue())

    def test_diagnostics_processes_dispatches_to_control_service(self):
        args = types.SimpleNamespace(name="diagnostics", ssh_url="myvps", confirm=False,
                                     ssh=False, processes=True)
        remote = {"control_url": "https://control.example.test"}
        with patch.object(remote_cmd.sr, "get_remote", return_value=remote), \
                patch.object(remote_cmd.sr, "remote_diagnostics", return_value={}) as probe, \
                redirect_stdout(StringIO()):
            remote_cmd._cmd_service(args, as_json=True)
        probe.assert_called_once_with(remote, include_processes=True)

    def test_tailscale_service_migration_omits_control_url_from_unit_identity(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                              control_transport="tailscale", tailscale_host="100.64.1.2",
                              control_url="http://100.64.1.2:9174", bearer_token="a" * 64)
                args = types.SimpleNamespace(name="migrate", ssh_url="myvps", confirm=False, plan=False)
                with patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value={"legacy_pidfile": "absent"}), \
                     patch.object(remote_cmd.sr, "migrate_remote_mcp_service", return_value={"status": "planned", "service": {}}) as migrate, \
                     patch("sandbox.hosting.login_reapply_plan.plan", return_value={}), \
                     patch("builtins.print"):
                    remote_cmd._cmd_service(args, as_json=True)
                self.assertIsNone(migrate.call_args.args[4])

    def test_service_migration_plan_warns_before_replacing_another_revision(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                              control_transport="tailscale", tailscale_host="100.64.1.2",
                              bearer_token="a" * 64)
                args = types.SimpleNamespace(name="migrate", ssh_url="myvps", confirm=False, plan=False)
                observed = {"legacy_pidfile": "absent", "runtime_revision_state": "mismatch",
                            "installed_runtime_revision": "pinned-rev",
                            "local_runtime_revision": "local-rev"}
                out = StringIO()
                with patch.object(remote_cmd.sr, "remote_mcp_service_status", return_value=observed), \
                     patch.object(remote_cmd.sr, "migrate_remote_mcp_service",
                                  return_value={"status": "planned", "service": {}}), \
                     patch("sandbox.hosting.login_reapply_plan.plan", return_value={}), \
                     redirect_stdout(out):
                    remote_cmd._cmd_service(args, as_json=True)
                data = json.loads(out.getvalue())["data"]
                self.assertEqual(data["replaces_revision"], "pinned-rev")
                self.assertIn("pinned to the installed revision", data["warnings"][0])

    def test_service_migration_plan_records_read_only_legacy_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                              control_transport="https", control_url="https://sandbox.example.test",
                              mcp_port=9174, bearer_token="a" * 64)
                args = MagicMock()
                args.name = "migrate"
                args.ssh_url = "myvps"
                args.confirm = False
                with patch.object(sr, "remote_mcp_service_status", return_value={"legacy_pidfile": "present"}) as status, \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(sr, "ssh_run") as ssh_run, patch("builtins.print") as printed:
                    remote_cmd._cmd_service(args, as_json=True)
                # The only remote calls are the read-only login runtime and
                # unfinished-job listings.
                from sandbox.hosting import login_reapply_plan
                from sandbox.remote_runtime import pins
                # The second listing keeps only the jobs the gate refuses over.
                self.assertEqual([shlex.split(call.args[1])[:3] for call in ssh_run.call_args_list],
                                 [["python3", "-c", login_reapply_plan._PROGRAM],
                                  ["python3", "-c", pins.ACTIVE_JOBS_PROGRAM],
                                  ["python3", "-c", pins.ACTIVE_JOBS_PROGRAM]])
                self.assertEqual(shlex.split(ssh_run.call_args_list[2].args[1])[-1], "blocking")
                upload.assert_not_called()
                payload = json.loads(printed.call_args.args[0])
                self.assertEqual(payload["status"], "planned")
                self.assertTrue(payload["data"]["legacy_pidfile_detected"])
                # An unreadable job listing is reported, never a pass or a failure.
                self.assertEqual(payload["data"]["active_jobs"]["state"],
                                 "remote_jobs_gate_unavailable")
                self.assertEqual(payload["data"]["blockers"],
                                 [{"code": "remote_jobs_gate_unavailable"}])
                self.assertNotIn("a" * 64, json.dumps(payload))

    def test_confirmed_service_migration_stages_runtime_before_handoff(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                              control_transport="https", control_url="https://sandbox.example.test",
                              mcp_port=9174, bearer_token="a" * 64)
                args = MagicMock()
                args.name = "migrate"
                args.ssh_url = "myvps"
                args.confirm = True
                args.upload_timeout = 712
                expected_entry = sr.get_remote("myvps")
                service = sr.remote_mcp_service_record("127.0.0.1", 9174, "https://sandbox.example.test")
                with patch.object(sr, "remote_mcp_service_status", return_value={
                             "legacy_pidfile": "present", "installed_source_revision": "d" * 40}), \
                     patch.object(remote_cmd, "_local_git_revision", return_value="f" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(sr, "migrate_remote_mcp_service", return_value={"status": "applied", "service": service}) as migrate, \
                     patch("builtins.print") as printed:
                    remote_cmd._cmd_service(args, as_json=True)
                upload.assert_called_once_with(
                    expected_entry, source_revision="f" * 40, upload_timeout=712
                )
                self.assertTrue(migrate.call_args.kwargs["legacy_pidfile"])
                self.assertEqual(migrate.call_args.kwargs["source_revision"], "f" * 40)
                # The remote still runs the release built from the older source.
                warnings = json.loads(printed.call_args.args[0])["data"]["warnings"]
                self.assertTrue(any(f"built from {'d' * 40} was kept" in item for item in warnings))

    def test_service_migration_upload_timeout_has_typed_json_error(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                              control_transport="https", control_url="https://sandbox.example.test",
                              mcp_port=9174, bearer_token="a" * 64)
                args = types.SimpleNamespace(name="migrate", ssh_url="myvps", confirm=True)
                timeout = remote_cmd.RemoteRuntimeSourceTimeout(
                    "runtime source upload timed out after 300s; remote completion is unknown; inspect the remote before retrying"
                )
                with patch.object(remote_cmd.sr, "remote_mcp_service_status",
                                  return_value={"legacy_pidfile": "absent"}), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  side_effect=timeout), \
                     patch.object(remote_cmd, "_migrate_pin_gate", return_value=([], [])), \
                     patch.object(remote_cmd, "_migrate_jobs_precheck"), \
                     redirect_stdout(StringIO()) as output, \
                     self.assertRaises(SystemExit) as raised:
                    remote_cmd._cmd_service(args, as_json=True)
                # 85a00075: a failed migrate --json exits non-zero.
                self.assertEqual(raised.exception.code, 1)
                payload = json.loads(output.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"],
                                 "remote_runtime_source_timeout")
                self.assertIn("completion is unknown", payload["error"]["message"])

    def test_down_without_confirmation_is_plan_only(self):
        args = MagicMock()
        args.name = "myvps"
        args.confirm = False
        with patch.object(sr, "get_remote", return_value={"ssh": "ubuntu@1.2.3.4"}), \
             patch.object(sr, "stop_remote_mcp_server") as stop, patch("builtins.print") as printed:
            remote_cmd._cmd_down(args, as_json=True)
        stop.assert_not_called()
        self.assertEqual(json.loads(printed.call_args.args[0])["status"], "planned")

    def test_up_preserves_indeterminate_runtime_source_code(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote(
                    "myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                    control_transport="https", control_host="sandbox.example.test",
                    control_url="https://sandbox.example.test", mcp_port=9174,
                    bearer_token="a" * 64,
                )
                args = types.SimpleNamespace(
                    name="myvps", confirm=True, upload_timeout=300,
                )
                error = StringIO()
                with patch.object(remote_cmd.sr, "remote_mcp_service_status",
                                  return_value={"probe_state": "complete"}), \
                     patch.object(remote_cmd, "_local_git_revision", return_value="f" * 40), \
                     patch.object(remote_cmd, "_upload_runtime_source",
                                  side_effect=remote_cmd.RemoteRuntimeSourceIndeterminate(
                                      "publication state requires inspection")), \
                     redirect_stderr(error), self.assertRaises(SystemExit):
                    remote_cmd._cmd_up(args, as_json=True)
                self.assertIn("remote_runtime_source_indeterminate", error.getvalue())

    def test_confirmed_up_refuses_incomplete_probe_before_upload(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote(
                    "myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                    control_transport="https", control_host="sandbox.example.test",
                    control_url="https://sandbox.example.test", mcp_port=9174,
                    bearer_token="a" * 64,
                )
                args = types.SimpleNamespace(name="myvps", confirm=True, upload_timeout=300)
                error = StringIO()
                incomplete = {
                    "probe_state": "partial", "probe_error": "systemctl_probe_timeout",
                    "ownership": "unknown",
                }
                with patch.object(remote_cmd.sr, "remote_mcp_service_status",
                                  return_value=incomplete), \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(remote_cmd.sr, "migrate_remote_mcp_service") as migrate, \
                     redirect_stderr(error), self.assertRaises(SystemExit):
                    remote_cmd._cmd_up(args, as_json=True)
                upload.assert_not_called()
                migrate.assert_not_called()
                self.assertIn("systemctl_probe_timeout", error.getvalue())

    def test_confirmed_up_uses_the_verified_migration_path(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True,
                              control_transport="https", control_host="sandbox.example.test",
                              control_url="https://sandbox.example.test", mcp_port=9174,
                              bearer_token="a" * 64)
                args = MagicMock()
                args.name = "myvps"
                args.confirm = True
                args.upload_timeout = 713
                expected_entry = sr.get_remote("myvps")
                service = sr.remote_mcp_service_record("127.0.0.1", 9174, "https://sandbox.example.test")
                with patch.object(remote_cmd, "_local_git_revision", return_value="f" * 40), \
                     patch.object(remote_cmd, "_assert_clean_source_revision"), \
                     patch.object(remote_cmd, "_upload_runtime_source") as upload, \
                     patch.object(sr, "remote_mcp_service_status", return_value={"legacy_pidfile": "present"}), \
                     patch.object(sr, "configure_https_proxy") as proxy, \
                     patch.object(sr, "migrate_remote_mcp_service", return_value={"status": "applied", "service": service}) as migrate, \
                     patch("builtins.print"):
                    remote_cmd._cmd_up(args, as_json=True)
                upload.assert_called_once_with(
                    expected_entry, source_revision="f" * 40, upload_timeout=713
                )
                proxy.assert_called_once()
                self.assertTrue(migrate.call_args.kwargs["confirm"])
                self.assertTrue(migrate.call_args.kwargs["legacy_pidfile"])
                self.assertEqual(migrate.call_args.kwargs["source_revision"], "f" * 40)


class TestDeployRequiresProvisionedRemote(unittest.TestCase):
    def test_deploy_to_unprovisioned_remote_dies(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=False)
                args = MagicMock()
                args.project_dir = d
                args.remote = "myvps"
                args.json = False
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config",
                                   return_value={"root": d, "slug": "proj"}):
                    with self.assertRaises(SystemExit):
                        deploy_cmd.cmd_deploy(None, args)

    def test_deploy_to_unregistered_remote_dies(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock()
                args.project_dir = d
                args.remote = "does-not-exist"
                args.json = False
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config",
                                   return_value={"root": d, "slug": "proj"}):
                    with self.assertRaises(SystemExit):
                        deploy_cmd.cmd_deploy(None, args)

    def test_json_deploy_to_unregistered_remote_returns_json(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock()
                args.project_dir = d
                args.remote = "does-not-exist"
                args.json = True
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config",
                                  return_value={"root": d, "slug": "proj"}), \
                     patch("builtins.print") as mock_print:
                    with self.assertRaises(SystemExit):
                        deploy_cmd.cmd_deploy(None, args)
                result = json.loads(mock_print.call_args[0][0])
                self.assertFalse(result["ok"])
                self.assertEqual(result["remote"], "does-not-exist")
                self.assertIn("no remote named", result["error"])


    def test_json_deploy_from_invalid_checkout_name_returns_json(self):
        with tempfile.TemporaryDirectory() as parent:
            d = Path(parent) / "Review.Worktree"
            d.mkdir()
            with _patched_config_local(Path(parent) / "sandbox.local.yml"):
                args = MagicMock()
                args.project_dir = str(d)
                args.remote = "vps"
                args.json = True
                args.instance = None
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config",
                                  return_value={"root": str(d), "slug": "proj"}), \
                     patch("builtins.print") as mock_print:
                    with self.assertRaises(SystemExit):
                        deploy_cmd.cmd_deploy(None, args)
                result = json.loads(mock_print.call_args[0][0])
                self.assertFalse(result["ok"])
                self.assertIn("invalid project slug", result["error"])
                self.assertIn("Review.Worktree", result["error"])

class TestRejectHerdProjects(unittest.TestCase):
    def test_herd_configured_project_raises(self):
        with self.assertRaises(ValueError):
            sr.reject_herd_projects({"server": "herd"})

    def test_non_herd_project_is_fine(self):
        sr.reject_herd_projects({"server": "nginx"})  # does not raise
        sr.reject_herd_projects({})  # missing server key does not raise

    def test_deploy_to_herd_project_dies_before_touching_the_remote(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = MagicMock()
                args.project_dir = d
                args.remote = "myvps"
                args.json = False
                sc = deploy_cmd._core()
                with patch.object(
                    sc, "load_project_config",
                    return_value={"root": d, "slug": "proj", "server": "herd"},
                ):
                    with patch("subprocess.run") as mock_run:
                        with self.assertRaises(SystemExit):
                            deploy_cmd.cmd_deploy(None, args)
                        mock_run.assert_not_called()


class TestDeployEnsureExpose(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="deploy-exposure-")
        self.addCleanup(directory.cleanup)
        patcher = patch.object(sr, "RUNTIME_DIR", Path(directory.name) / "runtime")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _exposure_args(self, root, **overrides):
        values = dict(
            project_dir=str(root), remote="myvps", json=True,
            ensure=True, expose=True, domain="default-demo.sandbox.asb.bd",
            plugin_slug="demo", label="default", request_id=None,
            source_ref=None, ref=None, instance=None, include=None,
            alias=None, prune_routes=False, pro_plugins=False,
            deploy_timeout=None, verify_timeout=None,
        )
        values.update(overrides)
        return types.SimpleNamespace(**values)

    @contextmanager
    def _exposure_owners(self, root, *, kind="wordpress"):
        """Keep the real attempt, receipt joins, store, and route aggregator."""
        from sandbox.delivery import exposure, routes
        from sandbox.delivery.models import canonical_digest, now
        from sandbox.server_config.models import (
            creation_digest, validate_creation_context, validate_creation_receipt,
            validate_url_mutation_result,
        )

        owners = types.SimpleNamespace(context=None, receipt=None)
        incarnation = "inc_" + "1" * 32

        def prepare(_entry, target, label, *, operation_id, request_id,
                    delivery_intent_digest, target_scope_digest, create_allowed):
            self.assertEqual(target, "/remote/demo")
            self.assertEqual(label, "default")
            self.assertTrue(create_allowed)
            fields = {
                "schema_version": 1, "delivery_intent_digest": delivery_intent_digest,
                "target_scope_digest": target_scope_digest,
                "project_identity": "remote-demo",
                "project_root_digest": creation_digest(target), "label": label,
                "instance_config_digest": "sha256:" + "e" * 64,
                "create_allowed": create_allowed,
            }
            owners.context = validate_creation_context({
                "schema_version": 1, "operation_id": operation_id,
                "request_id": request_id, "job_id": None,
                "intent_digest": creation_digest(fields), "intent_fields": fields,
                **{key: fields[key] for key in (
                    "project_identity", "project_root_digest", "label")},
            })
            stamp = now()
            owners.receipt = validate_creation_receipt({
                **{key: owners.context[key] for key in (
                    "schema_version", "operation_id", "request_id", "job_id",
                    "intent_digest", "project_identity", "project_root_digest", "label")},
                "instance_id": "demo", "instance_incarnation_id": incarnation,
                "relation": "reused", "owner_commit_at": stamp,
                "completion": "succeeded", "completed_at": stamp, "result_code": None,
            })
            return {"ok": True, "schema_version": 1,
                    "creation_context": owners.context}

        def receipt(_entry, target, label, *, creation_context):
            self.assertEqual(target, "/remote/demo")
            self.assertEqual(label, "default")
            self.assertEqual(creation_context, owners.context)
            return {"ok": True, "schema_version": 1,
                    "creation_receipt": owners.receipt, "instance": "demo",
                    "instance_incarnation_id": incarnation, "lookup_only": True}

        def set_url(_entry, target, instance, url, *, label, creation_context,
                    expected_incarnation):
            self.assertEqual((target, instance, label), ("/remote/demo", "demo", "default"))
            self.assertEqual(creation_context, owners.context)
            self.assertEqual(expected_incarnation, incarnation)
            self.assertTrue(url.startswith("https://"))
            return validate_url_mutation_result({
                "operation_id": creation_context["operation_id"],
                "request_id": creation_context["request_id"],
                "target_digest": creation_context["intent_fields"]["target_scope_digest"],
                "expected_incarnation": incarnation, "observed_incarnation": incarnation,
                "before_observed_at": now(), "finished_at": now(),
                "writes": {"home": "succeeded", "siteurl": "succeeded"},
                "readback": {"home": True, "siteurl": True},
                "result_code": "remote_instance_url_verified",
            })

        class RouteProcess:
            """Synthetic worker output; observe_routes still validates and joins it."""
            returncode = 0

            def __init__(self, argv, **_kwargs):
                self.args = argv
                self.stdin, self.stdout = io.BytesIO(), io.BytesIO()

            def communicate(self, payload, timeout):
                contract = json.loads(payload)["contract"]
                stamp = now()
                hosts = []
                for hostname in contract["hostnames"]:
                    checks = [{
                        "path": check["path"], "result": "passed", "attempts": 1,
                        "started_at": stamp, "finished_at": stamp,
                        "origin": "https://" + hostname,
                        "status": check["statuses"][0], "query_preserved": True,
                        "http_upgrade": True, "tls": "passed", "redirect_count": 0,
                        "marker_digests": [canonical_digest(marker)
                                           for marker in check["markers"]],
                    } for check in contract["delivery"]["routes"]["checks"]]
                    hosts.append({
                        "hostname": hostname,
                        "dns": {"result": "passed", "observed_at": stamp,
                                "address_count": 1, "address_digest": "sha256:" + "f" * 64},
                        "checks": checks, "release_identity": {"state": "unsupported"},
                    })
                return json.dumps({"hosts": hosts}).encode(), b""

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        # Shadow only the route module's subprocess reference. Patching the
        # shared subprocess.Popen would also intercept the local Git reader.
        route_transport = types.SimpleNamespace(
            Popen=RouteProcess, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(exposure, "RUNTIME_DIR", root / "delivery-home" / "runtime"))
            stack.enter_context(patch.object(deploy_cmd, "source_commit", return_value="a" * 40))
            stack.enter_context(patch.object(sr, "resolve_sandbox_home", return_value="/srv/sandbox"))
            stack.enter_context(patch("sandbox.resources.context.authenticated_target_identity",
                return_value={"schema_version": 1, "target_identity": "b" * 24,
                              "evidence_state": "known", "observed_at": now()}))
            owners.capability = stack.enter_context(patch.object(sr, "remote_creation_capability",
                return_value={"ok": True, "schema_version": 1,
                              "capabilities": ["instance_creation_receipt_v1"],
                              "kind": kind, "scope": "controller_support"}))
            owners.prepare = stack.enter_context(patch.object(sr, "prepare_creation_context", side_effect=prepare))
            owners.read = stack.enter_context(patch.object(sr, "read_remote_creation_receipt", side_effect=receipt))
            owners.set_url = stack.enter_context(patch.object(sr, "set_remote_instance_url", side_effect=set_url))
            stack.enter_context(patch.object(routes, "subprocess", route_transport))
            for name in ("ssh_run", "ssh_stream", "remote_host_memory_request"):
                stack.enter_context(patch.object(sr, name,
                    side_effect=AssertionError("unexpected remote transport in exposure fixture")))
            yield owners

    def _creation_attempt(self, root, entry):
        return deploy_cmd.ExposureAttempt(
            {"root": str(root), "kind": "wordpress"}, "myvps", entry,
            label="default", kind="deploy_exposure", commit="a" * 40,
            dirty_digest=None, prepared=None, request_id="fixture-ensure",
        )

    def test_deploy_forwards_explicit_push_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = MagicMock(
                    project_dir=str(root), remote="myvps", source_ref=None,
                    json=True, ensure=False, expose=False, pro_plugins=False,
                    deploy_timeout=900, include=None, plugin_slug=None,
                )
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config", return_value={
                        "root": str(root), "slug": "demo", "kind": "wordpress"}), \
                     patch.object(deploy_cmd, "preflight_project_capability", return_value=None), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo") as ensure_repo, \
                     patch.object(sr, "current_branch", return_value="latest"), \
                     patch.object(sr, "push_commits", return_value="a" * 40) as push, \
                     patch.object(sr, "update_target_to", return_value=0), \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch("builtins.print"):
                    deploy_cmd.cmd_deploy(None, args)
                ensure_repo.assert_called_once_with(
                    sr.get_remote("myvps"), root, home_timeout=900
                )
                self.assertEqual(push.call_args.kwargs["push_timeout"], 900)

    def test_deploy_in_a_job_gives_its_time_to_the_push_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = types.SimpleNamespace(
                    project_dir=str(root), remote="myvps", source_ref=None,
                    json=True, ensure=False, expose=False, pro_plugins=False,
                    deploy_timeout=None, include=None, plugin_slug=None,
                )
                sc = deploy_cmd._core()
                expired = sr.RemotePushTimeout(1740, sent="45% of the objects")
                with patch.object(sc, "load_project_config", return_value={
                        "root": str(root), "slug": "demo", "kind": "wordpress"}), \
                     patch.object(deploy_cmd, "preflight_project_capability", return_value=None), \
                     patch.object(sr, "remote_push_timeout_for_current_job", side_effect=[1740, 1650]), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo") as ensure_repo, \
                     patch.object(sr, "current_branch", return_value="latest"), \
                     patch.object(sr, "push_commits", side_effect=expired) as push, \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch("builtins.print") as printed, \
                     self.assertRaises(SystemExit):
                    deploy_cmd.cmd_deploy(None, args)
                # A server that hangs in the home lookup must not hold the job for its time.
                ensure_repo.assert_called_once_with(
                    sr.get_remote("myvps"), root, home_timeout=120
                )
                # The lookup used some of the job's time, so the push reads what is left then.
                self.assertEqual(push.call_args.kwargs["push_timeout"], 1650)
                payload = json.loads(printed.call_args.args[0])
                self.assertEqual(payload["error_code"], "remote_push_timeout")
                self.assertIn("after 1740 seconds; Git had sent 45% of the objects; raise the limit "
                              "with `sb deploy --deploy-timeout SECONDS`", json.dumps(payload))

    def test_deploy_home_timeout_is_typed_and_prevents_push(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = types.SimpleNamespace(
                    project_dir=str(root), remote="myvps", source_ref=None,
                    json=True, ensure=False, expose=False, pro_plugins=False,
                    deploy_timeout=901, include=None, plugin_slug=None,
                )
                sc = deploy_cmd._core()
                timeout = sr.RemoteHomeResolutionTimeout(901)
                with patch.object(sc, "load_project_config", return_value={
                        "root": str(root), "slug": "demo", "kind": "wordpress"}), \
                     patch.object(deploy_cmd, "preflight_project_capability", return_value=None), \
                     patch.object(sr, "ensure_deploy_repo", side_effect=timeout) as ensure_repo, \
                     patch.object(sr, "push_commits") as push, \
                     patch("builtins.print") as printed, \
                     self.assertRaises(SystemExit):
                    deploy_cmd.cmd_deploy(None, args)
                ensure_repo.assert_called_once_with(
                    sr.get_remote("myvps"), root, home_timeout=901
                )
                push.assert_not_called()
                payload = json.loads(printed.call_args.args[0])
                self.assertEqual(
                    payload["error_code"], "remote_home_resolution_timeout"
                )

    def test_detached_deploy_reports_source_mode_and_uses_immutable_push_ref(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = MagicMock(
                    project_dir=str(root), remote="myvps", source_ref=None,
                    json=True, ensure=False, expose=False, pro_plugins=False,
                    deploy_timeout=120, include=None, plugin_slug=None,
                )
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config", return_value={
                        "root": str(root), "slug": "demo", "kind": "wordpress"}), \
                     patch.object(deploy_cmd, "preflight_project_capability", return_value=None), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value=None), \
                     patch.object(sr, "push_commits", return_value="a" * 40) as push, \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch.object(sr, "update_target_to", return_value=0), \
                     patch("builtins.print") as printed:
                    deploy_cmd.cmd_deploy(None, args)
                result = json.loads(printed.call_args.args[0])
                self.assertTrue(result["ok"])
                self.assertEqual(result["source_mode"], "detached")
                self.assertTrue(push.call_args.kwargs["allow_detached"])

    def test_json_deploy_reports_remote_branch_divergence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = MagicMock(
                    project_dir=str(root), remote="myvps", source_ref=None,
                    json=True, ensure=False, expose=False, pro_plugins=False,
                    deploy_timeout=120, include=None, plugin_slug=None,
                )
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config", return_value={
                        "root": str(root), "slug": "demo", "kind": "wordpress"}), \
                     patch.object(deploy_cmd, "preflight_project_capability", return_value=None), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value="latest"), \
                     patch.object(sr, "push_commits",
                                  side_effect=sr.RemoteBranchDiverged()), \
                     patch("builtins.print") as printed:
                    with self.assertRaises(SystemExit) as raised:
                        deploy_cmd.cmd_deploy(None, args)
                self.assertEqual(raised.exception.code, 1)
                result = json.loads(printed.call_args.args[0])
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "remote_branch_diverged")
                self.assertIn("force-push is disabled", result["error"])

    def test_deploy_rejects_global_instance_selector_before_remote_mutation(self):
        for ensure, expose in ((False, False), (True, True)):
            with self.subTest(ensure=ensure, expose=expose), tempfile.TemporaryDirectory() as d:
                args = types.SimpleNamespace(
                    project_dir=d,
                    remote="myvps",
                    instance="wrong-instance",
                    source_ref=None,
                    json=True,
                    ensure=ensure,
                    expose=expose,
                )
                with patch.object(sr, "get_remote") as get_remote, \
                     patch.object(sr, "ensure_deploy_repo") as ensure_repo, \
                     patch.object(sr, "registered_remote_lock"), \
                     patch("builtins.print") as mock_print, \
                     self.assertRaises(SystemExit) as raised:
                    deploy_cmd.cmd_deploy(None, args)

                self.assertEqual(raised.exception.code, 1)
                payload = json.loads(mock_print.call_args.args[0])
                self.assertFalse(payload["ok"])
                self.assertIn("cannot target --instance", payload["error"])
                get_remote.assert_not_called()
                ensure_repo.assert_not_called()

    def test_remote_plugin_activation_targets_returned_instance_explicitly(self):
        remote = {"ssh": "ubuntu@example.test"}
        result = subprocess.CompletedProcess([], 0, stdout="", stderr="")

        with patch.object(sr, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(sr, "remote_sb_path", return_value="/usr/local/bin/sb"), \
             patch.object(sr, "ssh_run", return_value=result) as run:
            sr.activate_remote_plugin(
                remote, "/srv/deploy/demo", "demo-default", "demo"
            )

        command = run.call_args.args[1]
        self.assertIn(
            "/usr/local/bin/sb --instance demo-default wp plugin activate demo",
            command,
        )
        self.assertIn("ln -sT --", command)
        self.assertNotIn("rm -", command)

    def test_remote_root_fallback_keeps_an_existing_nested_plugin_link(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / "demo"
            nested = root / "plugins/demo"
            nested.mkdir(parents=True)
            link = home / "runtime/wp-demo-default/wp-content/plugins/demo"
            link.parent.mkdir(parents=True)
            link.symlink_to(nested)

            def run_fixture(_remote, command, **_kwargs):
                return run_test_process(["/bin/sh", "-c", command], capture_output=True, text=True)

            with patch.object(sr, "resolve_sandbox_home", return_value=str(home)), \
                 patch.object(sr, "remote_sb_path", return_value="/usr/bin/false"), \
                 patch.object(sr, "ssh_run", side_effect=run_fixture) as run:
                sr.activate_remote_plugin({}, str(root), "demo-default", "demo")

            self.assertEqual(link.readlink(), nested)
            run.assert_called_once()

    def test_remote_plugin_activation_refuses_an_unmounted_source(self):
        remote = {"ssh": "ubuntu@example.test"}
        missing = subprocess.CompletedProcess([], 42, stdout="", stderr="")
        with patch.object(sr, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(sr, "remote_sb_path", return_value="/usr/local/bin/sb"), \
             patch.object(sr, "ssh_run", return_value=missing) as run:
            with self.assertRaisesRegex(
                    RuntimeError, "instance=demo-default, target=/srv/deploy/demo"):
                sr.activate_remote_plugin(
                    remote, "/srv/deploy/demo", "demo-default", "demo"
                )
        self.assertEqual(run.call_count, 1)

    def test_default_instance_domain_uses_hyphenated_label_and_slug(self):
        self.assertEqual(
            sr.default_instance_domain("default", "my.plugin", "Sandbox.Example.Test."),
            "default-my-plugin.sandbox.example.test",
        )
        with patch("sandbox.config.public_domain.configured_public_base_domain",
                        return_value="sandbox.example.test"):
            self.assertEqual(
                sr.default_instance_domain("!!!", "!!!"),
                "default-project.sandbox.example.test",
            )

    def test_rewrite_instance_url_preserves_autologin_query(self):
        self.assertEqual(
            sr.rewrite_instance_url(
                "http://localhost:8188/?sandbox_autologin=abc123",
                "https://default-demo.sandbox.asb.bd",
            ),
            "https://default-demo.sandbox.asb.bd/?sandbox_autologin=abc123",
        )

    def test_deploy_can_ensure_activate_and_expose_remote_instance(self):
        self._assert_deploy_ensure_and_expose()

    def test_deploy_preserves_a_declared_nested_plugin_binding(self):
        self._assert_deploy_ensure_and_expose(plugin_path="./plugins/demo")

    def _assert_deploy_ensure_and_expose(self, plugin_path=None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            descriptor = {"slug": "demo"}
            pconf = {"root": str(root), "slug": "demo"}
            if plugin_path:
                descriptor["plugins"] = {"demo": plugin_path}
                pconf["plugins_resolved"] = {
                    "demo": {"source": {"kind": "path", "value": plugin_path}, "active": True},
                }
            (root / "sandbox.config.json").write_text(json.dumps(descriptor))
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = self._exposure_args(root)
                inst = {
                    "instance": "demo",
                    "label": "default",
                    "wordpress_port": 8188,
                    "url": "http://localhost:8188",
                    "login_url": "http://localhost:8188/?sandbox_autologin=abc123",
                }
                sc = deploy_cmd._core()
                with self._exposure_owners(root) as owners, \
                     patch.object(sc, "load_project_config", return_value=pconf), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value="main"), \
                     patch.object(sr, "push_commits", return_value="a" * 40), \
                     patch.object(sr, "update_target_to", return_value=0) as mock_overlay, \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch.object(sr, "list_remote_instances", return_value=[]), \
                     patch.object(sr, "ensure_remote_instance", return_value=inst) as mock_ensure, \
                     patch.object(sr, "reconcile_remote_instance", return_value=inst) as mock_apply, \
                     patch.object(sr, "activate_remote_plugin") as mock_activate, \
                     patch.object(sr, "configure_instance_https_route") as mock_route, \
                     patch.object(sr, "instance_route_hosts", return_value=[]), \
                     patch("builtins.print") as mock_print:
                    deploy_cmd.cmd_deploy(None, args)
                result = json.loads(mock_print.call_args[0][0])
                self.assertTrue(result["ok"])
                self.assertTrue(result["delivery"]["delivery_succeeded"])
                self.assertEqual(result["url"], "https://default-demo.sandbox.asb.bd")
                self.assertEqual(result["instance"]["admin_url"],
                                 "https://default-demo.sandbox.asb.bd/wp-admin/")
                self.assertEqual(
                    result["instance"]["login_url"],
                    "https://default-demo.sandbox.asb.bd/?sandbox_autologin=abc123",
                )
                mock_ensure.assert_called_once_with(
                    sr.get_remote("myvps"), "/remote/demo", "default",
                    creation_context=owners.context,
                )
                mock_overlay.assert_called_once_with(
                    sr.get_remote("myvps"), "/remote/demo", "a" * 40,
                    project_root=root, diff_text="",
                    untracked=["sandbox.config.json"],
                    overlay_snapshot=ANY,
                )
                mock_apply.assert_called_once_with(
                    sr.get_remote("myvps"), "/remote/demo", "default",
                    creation_context=owners.context,
                    expected_incarnation=owners.receipt["instance_incarnation_id"],
                )
                if plugin_path:
                    mock_activate.assert_not_called()
                else:
                    mock_activate.assert_called_once_with(
                        sr.get_remote("myvps"), "/remote/demo", "demo", "demo"
                    )
                mock_route.assert_called_once_with(
                    sr.get_remote("myvps"), "default-demo.sandbox.asb.bd", 8188
                )
                owners.set_url.assert_called_once_with(
                    sr.get_remote("myvps"), "/remote/demo", "demo",
                    "https://default-demo.sandbox.asb.bd", label="default",
                    creation_context=owners.context,
                    expected_incarnation=owners.receipt["instance_incarnation_id"],
                )

    def test_failed_remote_ensure_retains_resources_without_creation_receipt(self):
        entry = {"ssh": "ubuntu@example.test", "provisioned": True}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._exposure_owners(root) as owners, \
                 patch.object(sr, "list_remote_instances") as inventory, \
                 patch.object(sr, "ensure_remote_instance",
                              side_effect=RuntimeError("remote ensure timed out")) as ensure, \
                 patch.object(sr, "delete_remote_instance") as delete:
                owners.read.side_effect = None
                owners.read.return_value = {"ok": False, "schema_version": 1,
                                            "error": {"code": "creation_request_unknown"}}
                attempt = self._creation_attempt(root, entry)
                with self.assertRaisesRegex(RuntimeError, "remote ensure timed out"):
                    deploy_cmd._ensure_remote_instance_transactional(
                        entry, "/remote/demo", attempt=attempt)
                summary = attempt.finish(False)
                self.assertFalse(summary["delivery_succeeded"])
                self.assertEqual(attempt.operation["execution_state"], "unknown")
                self.assertEqual(attempt.operation["creation"]["result"], "pending")
                ensure.assert_called_once_with(
                    entry, "/remote/demo", "default", creation_context=owners.context)
                owners.read.assert_called_once_with(
                    entry, "/remote/demo", "default", creation_context=owners.context)
                inventory.assert_not_called()
                delete.assert_not_called()

    def test_remote_ensure_retains_resources_when_creation_receipt_is_foreign(self):
        entry = {"ssh": "ubuntu@example.test", "provisioned": True}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._exposure_owners(root) as owners, \
                 patch.object(sr, "list_remote_instances") as inventory, \
                 patch.object(sr, "ensure_remote_instance", return_value={"instance": "demo"}) as ensure, \
                 patch.object(sr, "delete_remote_instance") as delete:
                read_original = owners.read.side_effect

                def foreign_receipt(*args, **kwargs):
                    result = read_original(*args, **kwargs)
                    result["creation_receipt"] = dict(
                        result["creation_receipt"], request_id="foreign-request")
                    return result

                owners.read.side_effect = foreign_receipt
                attempt = self._creation_attempt(root, entry)
                with self.assertRaisesRegex(ValueError, "required_evidence_missing"):
                    deploy_cmd._ensure_remote_instance_transactional(
                        entry, "/remote/demo", attempt=attempt)
                self.assertFalse(attempt.finish(False)["delivery_succeeded"])
                self.assertEqual(attempt.operation["creation"]["state"], "conflicting")
                ensure.assert_called_once()
                owners.read.assert_called_once()
                inventory.assert_not_called()
                delete.assert_not_called()

    def test_remote_ensure_refuses_mutation_without_creation_context(self):
        entry = {"ssh": "ubuntu@example.test", "provisioned": True}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._exposure_owners(root) as owners, \
                 patch.object(sr, "list_remote_instances") as inventory, \
                 patch.object(sr, "ensure_remote_instance") as ensure, \
                 patch.object(sr, "delete_remote_instance") as delete:
                owners.prepare.side_effect = None
                owners.prepare.return_value = {"ok": False, "schema_version": 1,
                                               "error": {"code": "creation_request_unknown"}}
                attempt = self._creation_attempt(root, entry)
                with self.assertRaisesRegex(ValueError, "creation_context_unavailable"):
                    deploy_cmd._ensure_remote_instance_transactional(
                        entry, "/remote/demo", attempt=attempt)
                self.assertFalse(attempt.finish(False)["delivery_succeeded"])
                owners.read.assert_not_called()
                ensure.assert_not_called()
                inventory.assert_not_called()
                delete.assert_not_called()

    def test_source_ref_still_transfers_ignored_primary_descriptor(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            args = MagicMock(
                project_dir=str(root), remote="myvps", source_ref="v1.0.0",
                json=True, ensure=False, expose=False, pro_plugins=False,
            )
            sc = deploy_cmd._core()
            entry = {"ssh": "ubuntu@1.2.3.4", "provisioned": True}
            with patch.object(sc, "load_project_config", return_value={
                    "root": str(root), "slug": "demo", "kind": "wordpress"}), \
                 patch.object(sr, "get_remote", return_value=entry), \
                 patch.object(sr, "resolve_source_ref", return_value="a" * 40), \
                 patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                 patch.object(sr, "push_commits", return_value="a" * 40), \
                 patch.object(sr, "update_target_to", return_value=1) as overlay, \
                 patch("builtins.print"):
                deploy_cmd.cmd_deploy(None, args)
            overlay.assert_called_once_with(
                entry, "/remote/demo", "a" * 40, project_root=root,
                untracked=["sandbox.config.json"],
                overlay_snapshot=ANY,
            )

    def _expose_with_aliases(self, *, alias_arg, project_aliases=None,
                             existing_routes=(), prune=False):
        """Run one `deploy --ensure --expose` and report what it routed."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "sandbox.config.json").write_text(
                '{"slug":"demo","plugins":{"demo":"."}}'
            )
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = self._exposure_args(root, alias=alias_arg, prune_routes=prune)
                inst = {"instance": "demo", "label": "default",
                        "wordpress_port": 8188, "url": "http://localhost:8188"}
                pconf = {"root": str(root), "slug": "demo"}
                if project_aliases is not None:
                    pconf["aliases"] = project_aliases
                sc = deploy_cmd._core()
                with self._exposure_owners(root), \
                     patch.object(sc, "load_project_config", return_value=pconf), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value="main"), \
                     patch.object(sr, "push_commits", return_value="a" * 40), \
                     patch.object(sr, "update_target_to", return_value=0), \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch.object(sr, "list_remote_instances", return_value=[]), \
                     patch.object(sr, "ensure_remote_instance", return_value=inst), \
                     patch.object(sr, "reconcile_remote_instance", return_value=inst), \
                     patch.object(sr, "activate_remote_plugin"), \
                     patch.object(sr, "configure_instance_https_route") as route, \
                     patch.object(sr, "instance_route_hosts",
                                  return_value=list(existing_routes)), \
                     patch.object(sr, "remove_instance_https_route") as remove, \
                     patch("builtins.print") as mock_print:
                    deploy_cmd.cmd_deploy(None, args)
                result = json.loads(mock_print.call_args[0][0])
                self.assertTrue(result["delivery"]["delivery_succeeded"])
                routed = [c.args[1] for c in route.call_args_list]
                removed = [c.args[1] for c in remove.call_args_list]
                return result, routed, removed

    def test_expose_routes_each_declared_alias_to_the_same_port(self):
        result, routed, _ = self._expose_with_aliases(
            alias_arg=["cdn.example.com", "assets.example.com"])
        # The primary hostname is configured first: a failing alias must never
        # leave the instance unreachable on its own domain.
        self.assertEqual(routed, ["default-demo.sandbox.asb.bd",
                                  "cdn.example.com", "assets.example.com"])
        self.assertEqual(result["instance"]["alias_urls"],
                         ["https://cdn.example.com", "https://assets.example.com"])

    def test_expose_falls_back_to_the_project_declaration(self):
        _, routed, _ = self._expose_with_aliases(
            alias_arg=None, project_aliases=["cdn.example.com"])
        self.assertIn("cdn.example.com", routed)

    def test_an_explicit_alias_flag_overrides_the_project_declaration(self):
        _, routed, _ = self._expose_with_aliases(
            alias_arg=["only.example.com"], project_aliases=["cdn.example.com"])
        self.assertIn("only.example.com", routed)
        self.assertNotIn("cdn.example.com", routed)

    def test_stale_routes_are_reported_but_not_deleted_by_default(self):
        result, _, removed = self._expose_with_aliases(
            alias_arg=["cdn.example.com"],
            existing_routes=["default-demo.sandbox.asb.bd", "cdn.example.com",
                             "old-name.sandbox.asb.bd"])
        self.assertEqual(removed, [])
        self.assertEqual(result["instance"]["stale_routes"],
                         ["old-name.sandbox.asb.bd"])

    def test_prune_routes_deletes_only_the_undeclared_hostnames(self):
        result, _, removed = self._expose_with_aliases(
            alias_arg=["cdn.example.com"],
            existing_routes=["default-demo.sandbox.asb.bd", "cdn.example.com",
                             "old-name.sandbox.asb.bd"],
            prune=True)
        self.assertEqual(removed, ["old-name.sandbox.asb.bd"])
        self.assertEqual(result["instance"]["pruned_routes"],
                         ["old-name.sandbox.asb.bd"])
        self.assertEqual(result["instance"]["stale_routes"], [])

    def test_an_unreadable_route_inventory_does_not_fail_the_deploy(self):
        # The instance is already exposed and serving by then; losing the
        # inventory read is a reporting gap, not a deploy failure.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = self._exposure_args(root, alias=[])
                inst = {"instance": "demo", "label": "default",
                        "wordpress_port": 8188, "url": "http://localhost:8188"}
                sc = deploy_cmd._core()
                with self._exposure_owners(root), \
                     patch.object(sc, "load_project_config",
                                  return_value={"root": str(root), "slug": "demo"}), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value="main"), \
                     patch.object(sr, "push_commits", return_value="a" * 40), \
                     patch.object(sr, "update_target_to", return_value=0), \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch.object(sr, "list_remote_instances", return_value=[]), \
                     patch.object(sr, "ensure_remote_instance", return_value=inst), \
                     patch.object(sr, "reconcile_remote_instance", return_value=inst), \
                     patch.object(sr, "activate_remote_plugin"), \
                     patch.object(sr, "configure_instance_https_route"), \
                     patch.object(sr, "instance_route_hosts",
                                  side_effect=RuntimeError("ssh died")), \
                     patch("builtins.print") as mock_print:
                    deploy_cmd.cmd_deploy(None, args)
                result = json.loads(mock_print.call_args[0][0])
        self.assertTrue(result["ok"])
        self.assertTrue(result["delivery"]["delivery_succeeded"])
        self.assertEqual(result["url"], "https://default-demo.sandbox.asb.bd")
        self.assertEqual(result["instance"]["stale_routes"], [])

    def test_malformed_ensure_result_returns_actionable_json_error(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = self._exposure_args(root)
                sc = deploy_cmd._core()
                with self._exposure_owners(root), \
                     patch.object(sc, "load_project_config",
                                  return_value={"root": str(root), "slug": "demo"}), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value="main"), \
                     patch.object(sr, "push_commits", return_value="a" * 40), \
                     patch.object(sr, "update_target_to", return_value=0), \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch.object(sr, "list_remote_instances", return_value=[]), \
                     patch.object(sr, "ensure_remote_instance", return_value={"status": "ready"}), \
                     patch.object(sr, "reconcile_remote_instance") as reconcile, \
                     patch.object(sr, "configure_instance_https_route") as route, \
                     patch("builtins.print") as mock_print:
                    with self.assertRaises(SystemExit):
                        deploy_cmd.cmd_deploy(None, args)
                result = json.loads(mock_print.call_args[0][0])
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "instance_incarnation_changed")
                self.assertFalse(result["delivery"]["delivery_succeeded"])
                reconcile.assert_not_called()
                route.assert_not_called()

    def test_generic_deploy_can_ensure_and_expose_without_wordpress_calls(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            with _patched_config_local(root / "sandbox.local.yml"):
                sr.put_remote("myvps", ssh="ubuntu@1.2.3.4", provisioned=True)
                args = self._exposure_args(root, domain="app.example.com", plugin_slug=None)
                instance = {"instance": "demo", "label": "default", "kind": "compose",
                            "http_port": 4321, "url": "http://127.0.0.1:4321"}
                sc = deploy_cmd._core()
                delivery = {"schemaVersion": 1, "routes": {"checks": [{
                    "path": "/health", "statuses": [200],
                    "markers": [{"kind": "header_equals", "field": "X-Application",
                                 "expected": "demo"}],
                }]}}
                with self._exposure_owners(root, kind="compose") as owners, \
                     patch.object(sc, "load_project_config", return_value={
                         "root": str(root), "kind": "compose", "delivery": delivery}), \
                     patch("sandbox.commands.deploy.preflight_project_capability", return_value=None), \
                     patch.object(sr, "ensure_deploy_repo", return_value="/remote/demo"), \
                     patch.object(sr, "current_branch", return_value="main"), \
                     patch.object(sr, "push_commits", return_value="a" * 40), \
                     patch.object(sr, "update_target_to", return_value=0), \
                     patch.object(sr, "capture_uncommitted", return_value=("", [])), \
                     patch.object(sr, "list_remote_instances", return_value=[]), \
                     patch.object(sr, "ensure_remote_instance", return_value=instance), \
                     patch.object(sr, "activate_remote_plugin") as activate, \
                     patch.object(sr, "reconcile_remote_instance") as reconcile, \
                     patch.object(sr, "configure_instance_https_route") as route, \
                     patch.object(sr, "instance_route_hosts", return_value=[]), \
                     patch("builtins.print") as printed:
                    deploy_cmd.cmd_deploy(None, args)
                result = json.loads(printed.call_args[0][0])
                self.assertTrue(result["ok"])
                self.assertTrue(result["delivery"]["delivery_succeeded"])
                self.assertEqual(result["url"], "https://app.example.com")
                self.assertEqual(result["instance"]["url"], "https://app.example.com")
                route.assert_called_once_with(sr.get_remote("myvps"), "app.example.com", 4321)
                activate.assert_not_called()
                reconcile.assert_not_called()
                owners.set_url.assert_not_called()

    def test_generic_plugin_slug_is_rejected_before_remote_mutation(self):
        with tempfile.TemporaryDirectory() as d:
            with _patched_config_local(Path(d) / "sandbox.local.yml"):
                args = MagicMock(project_dir=d, remote="myvps", json=True,
                                 ensure=True, expose=False, plugin_slug="nope")
                sc = deploy_cmd._core()
                with patch.object(sc, "load_project_config", return_value={
                    "root": d, "kind": "compose"}), \
                     patch("sandbox.commands.deploy.preflight_project_capability", return_value=None), \
                     patch.object(sr, "get_remote") as get_remote, \
                     patch("builtins.print") as printed:
                    with self.assertRaises(SystemExit):
                        deploy_cmd.cmd_deploy(None, args)
                result = json.loads(printed.call_args[0][0])
                self.assertIn("--plugin-slug", result["error"])
                get_remote.assert_not_called()


class TestRemoteDeployMcpWrapper(unittest.TestCase):
    def _load_tool_module(self):
        class _Mcp:
            def tool(self):
                def decorator(fn):
                    return fn
                return decorator

        fake_app = types.ModuleType("app")
        fake_app.mcp = _Mcp()
        fake_app.SANDBOX_ROOT = ROOT
        fake_app._safe_json = json.loads
        fake_app._run_sandbox_json = lambda *_args, **_kwargs: None
        old_app = sys.modules.get("app")
        sys.modules["app"] = fake_app
        try:
            path = ROOT / "mcp" / "wp-server" / "tools" / "remote.py"
            spec = importlib.util.spec_from_file_location("remote_tool_under_test", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
        finally:
            if old_app is None:
                sys.modules.pop("app", None)
            else:
                sys.modules["app"] = old_app

    def test_remote_deploy_defaults_to_ensure_and_expose(self):
        module = self._load_tool_module()
        payload = {
            "ok": True,
            "remote": "myvps",
            "pushed_commit": "abc123",
            "uncommitted_files_applied": 0,
            "instance": {"instance": "demo"},
            "url": "https://default-demo.sandbox.asb.bd",
            "error": None,
        }
        with patch.object(module, "_run_sandbox_json", return_value={
            "timed_out": False, "returncode": 0, "stdout": json.dumps(payload),
            "stderr": "", "payload": payload,
        }) as mock_run:
            result = module.remote_deploy("/tmp/project", "myvps")
        self.assertTrue(result["ok"])
        cmd = mock_run.call_args[0][0]
        self.assertIn("--ensure", cmd)
        self.assertIn("--expose", cmd)

    def test_remote_deploy_forwards_domain_and_plugin_slug(self):
        module = self._load_tool_module()
        with patch.object(module, "_run_sandbox_json", return_value={
            "timed_out": False, "returncode": 0, "stdout": "",
            "stderr": "", "payload": {"ok": True, "remote": "myvps"},
        }) as mock_run:
            module.remote_deploy(
                "/tmp/project", "myvps",
                domain="default-demo.sandbox.asb.bd",
                plugin_slug="demo",
            )
        cmd = mock_run.call_args[0][0]
        self.assertIn("--domain", cmd)
        self.assertIn("default-demo.sandbox.asb.bd", cmd)
        self.assertIn("--plugin-slug", cmd)
        self.assertIn("demo", cmd)

    def test_remote_deploy_uses_runtime_aware_mcp_preflight_when_available(self):
        module = self._load_tool_module()
        calls = []
        with patch.object(module, "_require_project_deployment_capability",
                          side_effect=lambda project_dir: calls.append(project_dir)), \
             patch.object(module, "_run_sandbox_json", return_value={
                 "timed_out": False, "returncode": 0, "stdout": "",
                 "stderr": "", "payload": {"ok": True, "remote": "myvps"},
             }):
            result = module.remote_deploy("/tmp/generic-project", "myvps")
        self.assertTrue(result["ok"])
        self.assertEqual(calls, ["/tmp/generic-project"])

    def test_remote_deploy_redacts_ssh_target_in_error(self):
        module = self._load_tool_module()
        with patch.object(module, "_run_sandbox_json", return_value={
            "timed_out": False, "returncode": 1, "stdout": "",
            "stderr": "ssh: ubuntu@1.2.3.4 refused", "payload": None,
        }):
            result = module.remote_deploy("/tmp/project", "myvps")
        self.assertNotIn("ubuntu@1.2.3.4", result["error"])
        self.assertIn("[redacted SSH target]", result["error"])

    def test_remote_deploy_timeout_keeps_contract_shape(self):
        module = self._load_tool_module()
        with patch.object(module, "_run_sandbox_json", return_value={
            "timed_out": True, "returncode": None, "stdout": "",
            "stderr": "", "payload": None,
        }):
            result = module.remote_deploy("/tmp/project", "myvps")
        self.assertFalse(result["ok"])
        self.assertEqual(result["remote"], "myvps")
        self.assertIn("timed out", result["error"])


    def test_remote_module_does_not_conflate_host_memory_with_ssh_dispatch(self):
        from sandbox.core import _remote
        self.assertTrue(hasattr(_remote, "remote_host_memory_request"))
        self.assertFalse(hasattr(_remote, "remote_host_memory_ssh"))

if __name__ == "__main__":
    unittest.main()


class RemoteRemoveDryRunTests(unittest.TestCase):
    def test_dry_run_reports_and_keeps_the_registration(self):
        with patch.object(sr, "get_remote", return_value={"ssh": "alim@example"}), \
                patch.object(sr, "remove_remote") as remove:
            out = StringIO()
            with redirect_stdout(out):
                remote_cmd._cmd_remove(
                    types.SimpleNamespace(name="old", dry_run=True), True)
        remove.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["would_remove"], True)
        self.assertEqual(payload["removed"], False)

    def test_without_dry_run_removes(self):
        with patch.object(sr, "remove_remote", return_value=True) as remove:
            with redirect_stdout(StringIO()):
                remote_cmd._cmd_remove(
                    types.SimpleNamespace(name="old", dry_run=False), True)
        remove.assert_called_once_with("old")
