import types
import unittest
import contextlib
import io
import json
import os
from unittest import mock
from tests.subprocess_support import synthetic_environment

from sandbox.runtimes.base import OperationError, OperationResult


class RejectingService:
    def __init__(self):
        self.requests = []

    def invoke(self, request):
        self.requests.append(request)
        return OperationError(
            code="unsupported_capability",
            message="blocked before side effects",
            project_kind="test",
            requested_capability=request.operation,
        )


class TestRuntimeTransportPreflight(unittest.TestCase):
    def setUp(self):
        # These direct CLI fixtures model ordinary calls. A durable test job's
        # own identity must not silently change their credential policy.
        environment = mock.patch.dict(os.environ, synthetic_environment(), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        # The readiness gate (spec 063) has its own tests; these fixtures
        # resolve fake targets that must never reach live probes.
        for target in ("sandbox.readiness.gate.require_ready",
                       "sandbox.readiness.check.record_ensure"):
            patcher = mock.patch(target, return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_cli_ensure_preserves_typed_mount_refusal_json_and_human_guidance(self):
        import sandbox.commands.instances_cmd as commands

        service = mock.Mock()
        service.invoke.return_value = OperationResult(
            False, "ensure", "/tmp/project", "wordpress", {
                "ok": False, "mutated": False,
                "error": {
                    "code": "instance_mount_drift",
                    "message": "live source bind drift; run `sb apply --project-dir <project-dir>`",
                },
            },
        )
        for as_json in (True, False):
            args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                         create=False, json=as_json, local=True)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with self.subTest(json=as_json), \
                    mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                    self.assertRaises(SystemExit) as raised:
                commands.cmd_ensure({}, args)
            self.assertEqual(raised.exception.code, 1)
            if as_json:
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["error"]["code"], "instance_mount_drift")
                self.assertFalse(payload["mutated"])
            else:
                self.assertIn("instance_mount_drift", stderr.getvalue())
                self.assertIn("sb apply --project-dir <project-dir>", stderr.getvalue())

    def test_cli_ensure_rejects_before_legacy_ensure(self):
        import sandbox.commands.instances_cmd as commands

        service = RejectingService()
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=False)
        with mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                mock.patch.object(commands, "ensure_instance") as legacy, \
                self.assertRaises(SystemExit):
            commands.cmd_ensure({}, args)
        legacy.assert_not_called()
        self.assertEqual(service.requests[0].operation, "ensure")

    def test_cli_ensure_json_redacts_typed_operation_error(self):
        import sandbox.commands.instances_cmd as commands

        service = RejectingService()
        service.invoke = mock.Mock(return_value=OperationError(
            code="unsupported_capability",
            message="password=operation-error-password",
            project_kind="test",
            requested_capability="ensure",
        ))
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, local=True)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as raised:
            commands.cmd_ensure({}, args)

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload, {
            "ok": False,
            "error": {
                "code": "unsupported_capability",
                "message": "password=[REDACTED]",
            },
        })
        self.assertNotIn("operation-error-password", stdout.getvalue())

    def test_cli_ensure_json_redacts_config_error(self):
        import sandbox.commands.instances_cmd as commands

        class FixtureConfigError(Exception):
            pass

        service = mock.Mock()
        service.invoke.side_effect = FixtureConfigError(
            "authorization=Bearer config-error-authorization")
        core = types.SimpleNamespace(ConfigError=FixtureConfigError)
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, local=True)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(commands, "_core", return_value=core), \
                mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as raised:
            commands.cmd_ensure({}, args)

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload, {
            "ok": False,
            "error": {
                "code": "config_error",
                "message": "authorization=[REDACTED]",
            },
        })
        self.assertNotIn("config-error-authorization", stdout.getvalue())

    def test_cli_ensure_human_errors_are_redacted(self):
        import sandbox.commands.instances_cmd as commands

        operation_service = mock.Mock()
        operation_service.invoke.return_value = OperationError(
            code="unsupported_capability",
            message="password=human-operation-password",
        )
        config_service = mock.Mock()
        config_service.invoke.side_effect = RuntimeError(
            "authorization=Bearer human-config-authorization")
        cases = (
            (operation_service, "human-operation-password"),
            (config_service, "human-config-authorization"),
        )
        for service, secret in cases:
            args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                         create=False, json=False, local=True)
            stderr = io.StringIO()
            with self.subTest(secret=secret), \
                    mock.patch.object(commands, "_core", return_value=types.SimpleNamespace(
                        ConfigError=RuntimeError)), \
                    mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                    contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                commands.cmd_ensure({}, args)
            self.assertNotIn(secret, stderr.getvalue())
            self.assertIn("[REDACTED]", stderr.getvalue())

    def test_cli_apply_rejects_before_legacy_apply(self):
        import sandbox.commands.config_setup as commands

        service = RejectingService()
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default", json=False)
        with mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                mock.patch.object(commands, "apply_config") as legacy, \
                self.assertRaises(SystemExit):
            commands.cmd_apply_config({}, args)
        legacy.assert_not_called()
        self.assertEqual(service.requests[0].operation, "apply")

    def test_cli_apply_without_label_targets_sole_nondefault_instance(self):
        import sandbox.commands.config_setup as commands

        service = RejectingService()
        core = types.SimpleNamespace(
            ConfigError=RuntimeError,
            load_project_config=lambda pd: {"root": pd},
            registry_default_label=lambda root: "verify",
        )
        args = types.SimpleNamespace(project_dir="/tmp/project", label=None, json=False)
        with mock.patch.object(commands, "_core", return_value=core), \
                mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                self.assertRaises(SystemExit):
            commands.cmd_apply_config({}, args)
        self.assertEqual(service.requests[0].label, "verify")

    def test_cli_apply_json_redacts_local_instance_credentials(self):
        import sandbox.commands.config_setup as commands
        from sandbox.runtimes.base import OperationResult

        class SuccessfulService:
            def invoke(self, request):
                print("apply progress")
                return OperationResult(
                    True, "apply", request.project_root, "wordpress",
                    {
                        "instance": "nondefault-fixture",
                        "url": "https://nondefault-fixture.tst",
                        "login_url": (
                            "https://default-fixture.tst/"
                            "?sandbox_autologin=apply-login-sentinel"
                        ),
                        "autologin_token": "apply-token-sentinel",
                        "password": "apply-password-sentinel",
                        "authorization": "Bearer apply-auth-sentinel",
                    },
                )

        args = types.SimpleNamespace(
            project_dir="/tmp/project", label="nondefault", json=True,
        )
        output = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service",
                               return_value=SuccessfulService()), \
                contextlib.redirect_stdout(output):
            commands.cmd_apply_config({}, args)

        serialized = output.getvalue()
        payload = json.loads(serialized)
        self.assertEqual(payload["instance"], "nondefault-fixture")
        self.assertEqual(payload["url"], "https://nondefault-fixture.tst")
        self.assertEqual(
            payload["login_url"],
            "https://default-fixture.tst/?sandbox_autologin=%5BREDACTED%5D",
        )
        self.assertEqual(payload["autologin_token"], "[REDACTED]")
        self.assertEqual(payload["password"], "[REDACTED]")
        self.assertEqual(payload["authorization"], "[REDACTED]")
        for secret in (
            "apply-login-sentinel", "apply-token-sentinel",
            "apply-password-sentinel", "apply-auth-sentinel",
        ):
            self.assertNotIn(secret, serialized)

    def test_cli_ensure_json_redacts_local_instance_credentials(self):
        import sandbox.commands.instances_cmd as commands
        from sandbox.runtimes.base import OperationResult

        class SuccessfulService:
            def invoke(self, request):
                return OperationResult(
                    True, "ensure", request.project_root, "wordpress",
                    {
                        "instance": "fixture",
                        "url": "https://fixture.tst",
                        "login_url": "https://fixture.tst/?sandbox_autologin=login-token",
                        "autologin_token": "raw-token",
                        "password": "raw-password",
                        "authorization": "Bearer raw-authorization",
                    },
                )

        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True)
        output = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service",
                              return_value=SuccessfulService()), \
                contextlib.redirect_stdout(output):
            commands.cmd_ensure({}, args)
        serialized = output.getvalue()
        self.assertEqual(len(serialized.splitlines()), 1)
        payload = json.loads(serialized)
        self.assertEqual(payload["url"], "https://fixture.tst")
        self.assertEqual(
            payload["login_url"],
            "https://fixture.tst/?sandbox_autologin=%5BREDACTED%5D",
        )
        self.assertTrue(payload["login_url_redacted"])
        self.assertEqual(payload["autologin_token"], "[REDACTED]")
        self.assertEqual(payload["password"], "[REDACTED]")
        self.assertEqual(payload["authorization"], "[REDACTED]")
        for secret in ("login-token", "raw-token", "raw-password", "raw-authorization"):
            self.assertNotIn(secret, serialized)

    def test_cli_ensure_json_exits_nonzero_when_entry_not_ready_or_ok_false(self):
        import sandbox.commands.instances_cmd as commands
        from sandbox.runtimes.base import OperationResult

        cases = [
            {"ok": False, "status": "pending", "code": "instance_route_unavailable"},
            {"instance": "fixture", "ok": False, "status": "failed"},
            {"instance": "fixture", "ok": True, "status": "pending"},
        ]
        for entry in cases:
            with self.subTest(entry=entry):
                class MockService:
                    def invoke(self, request):
                        return OperationResult(
                            True, "ensure", request.project_root, "wordpress",
                            entry,
                        )

                args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                             create=False, json=True)
                output = io.StringIO()
                with mock.patch.object(commands, "wordpress_runtime_service",
                                       return_value=MockService()), \
                        contextlib.redirect_stdout(output), \
                        self.assertRaises(SystemExit) as raised:
                    commands.cmd_ensure({}, args)
                self.assertEqual(raised.exception.code, 1)
                payload = json.loads(output.getvalue())
                self.assertFalse(payload.get("ok", True))

    def test_cli_ensure_text_explains_localhost_fallback_for_configured_domain(self):
        import sandbox.commands.instances_cmd as commands
        from sandbox.runtimes.base import OperationResult
        entry = {"ok": True, "status": "ready", "instance": "fixture",
                 "url": "http://localhost:8123", "domain": "fixture.tst",
                 "root": "/tmp/project", "wordpress_port": 8123, "db_port": 1,
                 "mailpit_port": 2, "server": "nginx"}

        class MockService:
            def invoke(self, request):
                return OperationResult(True, "ensure", request.project_root, "wordpress", entry)

        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=False)
        output = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service",
                               return_value=MockService()), \
                mock.patch.object(commands, "_domain_port_alternative",
                                  return_value="http://fixture.tst:8123"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            commands.cmd_ensure({}, args)
        self.assertIn("clean URL fixture.tst did not answer", output.getvalue())
        self.assertIn("sb doctor", output.getvalue())
        self.assertIn("http://fixture.tst:8123 also answers", output.getvalue())

    def test_domain_port_alternative_requires_a_live_listener(self):
        import socket
        import sandbox.commands.instances_cmd as commands
        listener = socket.socket(); listener.bind(("127.0.0.1", 0)); listener.listen(1)
        port = listener.getsockname()[1]
        try:
            self.assertEqual(commands._domain_port_alternative(
                "localhost", f"http://localhost:{port}"), f"http://localhost:{port}")
        finally:
            listener.close()
        self.assertIsNone(commands._domain_port_alternative(
            "unresolvable.invalid", f"http://localhost:{port}", timeout=0.2))
        self.assertIsNone(commands._domain_port_alternative("x.tst", "http://localhost"))

    def _ensure_json_payload(self, login_url, **overrides):
        """Run `cmd_ensure --json` over one fixture record and parse its line."""
        import sandbox.commands.instances_cmd as commands
        from sandbox.runtimes.base import OperationResult

        class SuccessfulService:
            def invoke(self, request):
                return OperationResult(
                    True, "ensure", request.project_root, "wordpress",
                    {
                        "instance": "fixture",
                        "url": "https://fixture.tst",
                        "login_url": login_url,
                        "autologin_token": "raw-token",
                        "password": "raw-password",
                    },
                )

        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, **overrides)
        output = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service",
                               return_value=SuccessfulService()), \
                contextlib.redirect_stdout(output):
            commands.cmd_ensure({}, args)
        return output.getvalue(), json.loads(output.getvalue())

    def test_cli_ensure_json_redacts_autologin_in_progress_output(self):
        """Progress printed before the JSON document never carries the token.

        Feedback ea85cb29: the final document redacted login_url while the
        install progress line above it printed the full loopback autologin URL.
        """
        import sys
        import sandbox.commands.instances_cmd as commands
        from sandbox.runtimes.base import OperationResult

        token = "progress-login-sentinel"
        login_url = f"http://127.0.0.1:8188/?sandbox_autologin={token}"

        class ChattyService:
            def invoke(self, request):
                print(f"  Admin: {login_url}")
                print(f"autologin_token={token}", file=sys.stderr)
                return OperationResult(
                    True, "ensure", request.project_root, "wordpress",
                    {"instance": "fixture", "url": "http://127.0.0.1:8188",
                     "login_url": login_url},
                )

        for reveal in (False, True):
            with self.subTest(reveal_login=reveal):
                args = types.SimpleNamespace(
                    project_dir="/tmp/project", label="default", create=False,
                    json=True, local=True, reveal_login=reveal)
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(commands, "wordpress_runtime_service",
                                       return_value=ChattyService()), \
                        mock.patch("socket.gethostbyname", return_value="127.0.0.1"), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    commands.cmd_ensure({}, args)
                lines = out.getvalue().strip().splitlines()
                progress = "\n".join(lines[:-1]) + err.getvalue()
                self.assertIn("Admin: http://127.0.0.1:8188/", progress)
                self.assertNotIn(token, progress)
                payload = json.loads(lines[-1])
                if reveal:
                    # The explicit opt-in still governs the final document only.
                    self.assertEqual(payload["login_url"], login_url)
                else:
                    self.assertNotIn(token, out.getvalue() + err.getvalue())

    def test_cli_ensure_json_reveal_login_returns_local_autologin_url(self):
        """--reveal-login is the documented opt-in for a loopback instance."""
        login_url = "https://fixture.tst/?sandbox_autologin=login-token"
        with mock.patch("socket.gethostbyname", return_value="127.0.0.42"):
            serialized, payload = self._ensure_json_payload(login_url, reveal_login=True)
        self.assertEqual(payload["login_url"], login_url)
        self.assertFalse(payload["login_url_redacted"])
        # The opt-in covers login_url alone; every other credential stays redacted.
        self.assertEqual(payload["autologin_token"], "[REDACTED]")
        self.assertEqual(payload["password"], "[REDACTED]")
        for secret in ("raw-token", "raw-password"):
            self.assertNotIn(secret, serialized)

    def test_cli_ensure_json_reveal_login_stays_redacted_in_durable_job(self):
        login_url = "https://fixture.tst/?sandbox_autologin=durable-fixture-token"
        with mock.patch.dict(os.environ, {"SANDBOX_DURABLE_JOB_ID": "synthetic-job"}), \
             mock.patch("socket.gethostbyname", return_value="127.0.0.42"):
            serialized, payload = self._ensure_json_payload(login_url, reveal_login=True)
        self.assertTrue(payload["login_url_redacted"])
        self.assertNotIn("durable-fixture-token", serialized)

    def test_cli_ensure_json_reveal_login_returns_remote_autologin_url(self):
        """A remote ensure record qualifies too: E2E runners need a usable login.

        The remote redacts its own JSON, so the flag has to reach the VPS and
        the revealed field has to survive the local parse.
        """
        import sandbox.commands.instances_cmd as commands

        login_url = "https://remote.fixture.tst/?sandbox_autologin=remote-login"
        remote_result = {
            "ok": True, "instance": "fixture-master",
            "url": "https://remote.fixture.tst",
            "login_url": login_url,
            "autologin_token": "remote-token",
            "target": {"remote": "fixture-remote", "workspace": "default"},
        }
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, local=False,
                                     reveal_login=True)
        output = io.StringIO()
        with mock.patch("sandbox.commands.lifecycle._remote_lifecycle",
                        return_value=remote_result), \
                contextlib.redirect_stdout(output):
            commands.cmd_ensure({}, args)
        serialized = output.getvalue()
        payload = json.loads(serialized)
        self.assertEqual(payload["login_url"], login_url)
        self.assertFalse(payload["login_url_redacted"])
        self.assertEqual(payload["autologin_token"], "[REDACTED]")
        self.assertNotIn("remote-token", serialized)

    def test_remote_ensure_asks_the_vps_to_reveal_its_login_url(self):
        import sandbox.commands.lifecycle as commands
        from sandbox.core import _remote as remote

        login_url = "https://remote.fixture.tst/?sandbox_autologin=remote-login"
        record = {"ok": True, "instance": "fixture-master",
                  "url": "https://remote.fixture.tst", "login_url": login_url,
                  "autologin_token": "remote-token"}
        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        result = types.SimpleNamespace(returncode=0, stdout=json.dumps(record), stderr="")
        args = types.SimpleNamespace(remote="fixture-remote", local=False,
                                     project_dir="/tmp/project", workspace="default",
                                     reveal_login=True)
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(commands, "_remote_ensure_reachability",
                                  return_value=None), \
                mock.patch.object(remote, "deploy_exact_working_tree",
                                  return_value={"target_path": "/srv/project"}), \
                mock.patch.object(remote, "check_reachable_diagnostic",
                                  return_value={"reachable": True}), \
                mock.patch.object(remote, "prepare_remote_workspace",
                                  return_value="/srv/project-workspace"), \
                mock.patch.object(remote, "remote_sb_path", return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run_bounded",
                                  return_value=result) as ssh_run:
            ensured = commands._remote_lifecycle({}, args, "ensure")
        self.assertIn("--reveal-login", ssh_run.call_args.args[1])
        self.assertEqual(ensured["login_url"], login_url)
        # Only login_url is lifted out of the unredacted document.
        self.assertEqual(ensured["autologin_token"], "[REDACTED]")

    def test_remote_ensure_retries_without_reveal_login_on_older_runtime(self):
        """A remote staged from an older runtime must still boot the instance."""
        import sandbox.commands.lifecycle as commands
        from sandbox.core import _remote as remote

        record = {"ok": True, "instance": "fixture-master", "url": "http://localhost:8201"}
        rejected = types.SimpleNamespace(
            returncode=2, stdout="",
            stderr="sandbox: error: unrecognized arguments: --reveal-login")
        accepted = types.SimpleNamespace(returncode=0, stdout=json.dumps(record), stderr="")
        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        args = types.SimpleNamespace(remote="fixture-remote", local=False,
                                     project_dir="/tmp/project", workspace="default",
                                     reveal_login=True)
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(commands, "_remote_ensure_reachability",
                                  return_value=None), \
                mock.patch.object(remote, "deploy_exact_working_tree",
                                  return_value={"target_path": "/srv/project"}), \
                mock.patch.object(remote, "check_reachable_diagnostic",
                                  return_value={"reachable": True}), \
                mock.patch.object(remote, "prepare_remote_workspace",
                                  return_value="/srv/project-workspace"), \
                mock.patch.object(remote, "remote_sb_path", return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run_bounded",
                                  side_effect=[rejected, accepted]) as ssh_run, \
                contextlib.redirect_stdout(io.StringIO()):
            ensured = commands._remote_lifecycle({}, args, "ensure")
        self.assertEqual(ssh_run.call_count, 2)
        self.assertNotIn("--reveal-login", ssh_run.call_args.args[1])
        self.assertEqual(ensured["url"], "http://localhost:8201")

    def test_cli_ensure_json_reveal_login_refuses_non_loopback_host(self):
        """A deployed or rewritten URL never qualifies, flag or not."""
        with mock.patch("socket.gethostbyname", return_value="203.0.113.9"):
            serialized, payload = self._ensure_json_payload(
                "https://public.example/?sandbox_autologin=login-token",
                reveal_login=True,
            )
        self.assertEqual(
            payload["login_url"],
            "https://public.example/?sandbox_autologin=%5BREDACTED%5D",
        )
        self.assertTrue(payload["login_url_redacted"])
        self.assertNotIn("login-token", serialized)

    def test_cli_ensure_json_reveal_login_refuses_unresolvable_host(self):
        """Fail closed when the host cannot be proven loopback."""
        with mock.patch("socket.gethostbyname", side_effect=OSError("no such host")):
            serialized, payload = self._ensure_json_payload(
                "https://fixture.tst/?sandbox_autologin=login-token",
                reveal_login=True,
            )
        self.assertNotIn("login-token", serialized)
        self.assertIn("sandbox_autologin=%5BREDACTED%5D", payload["login_url"])
        self.assertTrue(payload["login_url_redacted"])

    def test_cli_ensure_json_reveal_login_keeps_already_redacted_input_safe(self):
        """A placeholder supplied by an older remote stays redacted."""
        serialized, payload = self._ensure_json_payload(
            "https://fixture.tst/?sandbox_autologin=%5BREDACTED%5D",
            reveal_login=True,
        )
        self.assertIn("sandbox_autologin=%5BREDACTED%5D", payload["login_url"])
        self.assertTrue(payload["login_url_redacted"])
        self.assertNotIn('"login_url_redacted":false', serialized)

    def test_cli_ensure_json_marks_malformed_autologin_url_redacted(self):
        import sandbox.commands.instances_cmd as commands

        malformed = "https://[broken/?sandbox_autologin=malformed-token"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            commands._print_ensure_json({
                "login_url": malformed,
                "login_url_redacted": False,
            })
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["login_url"], "[REDACTION_FAILED]")
        self.assertTrue(payload["login_url_redacted"])
        self.assertNotIn("malformed-token", output.getvalue())

    def test_cli_ensure_json_derives_redaction_status_instead_of_trusting_input(self):
        import sandbox.commands.instances_cmd as commands

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            commands._print_ensure_json({
                "login_url": "https://fixture.tst/?sandbox_autologin=secret",
                "login_url_redacted": False,
            })
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["login_url_redacted"])
        self.assertNotIn("secret", output.getvalue())

    def test_cli_ensure_json_omits_redaction_status_without_autologin(self):
        import sandbox.commands.instances_cmd as commands

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            commands._print_ensure_json({
                "login_url": "https://fixture.tst/wp-admin/",
                "login_url_redacted": False,
            })
        payload = json.loads(output.getvalue())
        self.assertNotIn("login_url_redacted", payload)

    def test_cli_ensure_json_redacts_remote_credentials(self):
        import sandbox.commands.instances_cmd as commands

        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, local=False)
        remote_result = {
            "ok": True,
            "url": "https://remote.fixture.tst",
            "login_url": "https://remote.fixture.tst/?sandbox_autologin=remote-login",
            "autologin_token": "remote-token",
            "nested": {"password": "remote-password", "state": "ready"},
        }
        output = io.StringIO()
        with mock.patch("sandbox.commands.lifecycle._remote_lifecycle",
                        return_value=remote_result), \
                contextlib.redirect_stdout(output):
            commands.cmd_ensure({}, args)

        serialized = output.getvalue()
        self.assertEqual(len(serialized.splitlines()), 1)
        payload = json.loads(serialized)
        self.assertEqual(payload["url"], "https://remote.fixture.tst")
        self.assertEqual(payload["nested"]["state"], "ready")
        self.assertEqual(payload["autologin_token"], "[REDACTED]")
        self.assertEqual(payload["nested"]["password"], "[REDACTED]")
        self.assertIn("sandbox_autologin=%5BREDACTED%5D", payload["login_url"])
        self.assertTrue(payload["login_url_redacted"])
        for secret in ("remote-login", "remote-token", "remote-password"):
            self.assertNotIn(secret, serialized)

    def test_cli_ensure_remote_failure_exits_nonzero_in_json_and_human_modes(self):
        import sandbox.commands.instances_cmd as commands

        remote_result = {
            "ok": False,
            "error": {"code": "remote_failed", "message": "token=hidden failure"},
        }
        for as_json in (True, False):
            args = types.SimpleNamespace(
                project_dir="/tmp/project", label="default", create=False,
                json=as_json, local=False,
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with self.subTest(json=as_json), \
                    mock.patch("sandbox.commands.lifecycle._remote_lifecycle",
                               return_value=remote_result), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr), \
                    self.assertRaises(SystemExit) as raised:
                commands.cmd_ensure({}, args)
            self.assertEqual(raised.exception.code, 1)
            serialized = stdout.getvalue() + stderr.getvalue()
            self.assertNotIn("token=hidden", serialized)
            self.assertIn("[REDACTED]", serialized)

    def test_cli_ensure_json_redacts_managed_native_success_credentials(self):
        import sandbox.commands.instances_cmd as commands

        service = mock.Mock()
        service.invoke.return_value = OperationResult(
            True, "ensure", "/tmp/project", "wordpress", {
                "ok": True,
                "state": "ready",
                "backend": {"address": "127.0.0.1", "port": 3306,
                            "password": "native-password"},
                "login_url": "https://native.fixture.tst/?sandbox_autologin=native-login",
                "autologin_token": "native-token",
            },
        )
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, local=True)
        output = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                contextlib.redirect_stdout(output):
            commands.cmd_ensure({}, args)

        serialized = output.getvalue()
        self.assertEqual(len(serialized.splitlines()), 1)
        payload = json.loads(serialized)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"], "ready")
        self.assertEqual(payload["backend"]["address"], "127.0.0.1")
        self.assertEqual(payload["backend"]["password"], "[REDACTED]")
        self.assertEqual(payload["autologin_token"], "[REDACTED]")
        self.assertIn("sandbox_autologin=%5BREDACTED%5D", payload["login_url"])
        self.assertTrue(payload["login_url_redacted"])
        for secret in ("native-password", "native-login", "native-token"):
            self.assertNotIn(secret, serialized)

    def test_cli_ensure_json_redacts_structured_failure_and_stderr(self):
        import sandbox.commands.instances_cmd as commands

        service = mock.Mock()
        service.invoke.return_value = OperationResult(
            False, "ensure", "/tmp/project", "wordpress", {
                "ok": False,
                "reason": {
                    "code": "provision_failed",
                    "message": "password=failure-password",
                    "failed_after": ["database"],
                },
                "login_url": "https://failure.fixture.tst/?sandbox_autologin=failure-login",
                "authorization": "Bearer failure-authorization",
            },
        )
        args = types.SimpleNamespace(project_dir="/tmp/project", label="default",
                                     create=False, json=True, local=True)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(commands, "wordpress_runtime_service", return_value=service), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            commands.cmd_ensure({}, args)

        serialized = stdout.getvalue()
        self.assertEqual(len(serialized.splitlines()), 1)
        payload = json.loads(serialized)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"]["code"], "provision_failed")
        self.assertEqual(payload["reason"]["message"], "password=[REDACTED]")
        self.assertEqual(payload["authorization"], "[REDACTED]")
        self.assertIn("sandbox_autologin=%5BREDACTED%5D", payload["login_url"])
        combined = serialized + stderr.getvalue()
        for secret in ("failure-password", "failure-login", "failure-authorization"):
            self.assertNotIn(secret, combined)

    def test_registered_generic_instance_can_use_generated_long_runtime_id(self):
        import sandbox.commands.instances_cmd as commands
        from sandbox.runtimes.base import OperationResult

        runtime_id = "generic-workspace-" + "a" * 30
        owner = {
            "root": "/tmp/generic-project",
            "kind": "compose",
            "label": "default",
        }
        service = mock.Mock()
        service.invoke.return_value = OperationResult(
            True, "destroy", owner["root"], "compose", {})
        args = types.SimpleNamespace(
            action="delete", name=runtime_id, yes=True)

        with mock.patch.object(
                commands, "_core",
                return_value=types.SimpleNamespace(
                    registry_find_instance=lambda _name: owner,
                    project_lock=lambda _root: contextlib.nullcontext())), \
                mock.patch.object(
                    commands, "runtime_service", return_value=service), \
                mock.patch.object(
                    commands, "_refresh_caddy_routes_after_instance_delete"), \
                contextlib.redirect_stdout(io.StringIO()):
            commands.cmd_instance({}, args)

        request = service.invoke.call_args.args[0]
        self.assertEqual(request.operation, "destroy")
        self.assertEqual(request.project_root, owner["root"])

    def test_instance_inventory_json_omits_autologin_urls(self):
        import sandbox.commands.instances_cmd as commands

        args = types.SimpleNamespace(project_dir=None, json=True)
        rows = [{
            "name": "fixture",
            "url": "http://localhost:8188",
            "login_url": (
                "http://localhost:8188/?sandbox_autologin=secret-token"),
        }]
        output = io.StringIO()
        with mock.patch.object(
                commands, "collect_instance_rows", return_value=rows), \
                contextlib.redirect_stdout(output):
            commands.cmd_instances({}, args)

        payload = json.loads(output.getvalue())
        self.assertNotIn("login_url", payload["instances"][0])
        self.assertNotIn("secret-token", output.getvalue())


class TestRemoteInstanceControl(unittest.TestCase):
    def test_remote_inventory_uses_selected_remote_without_local_rows(self):
        import sandbox.commands.instances_cmd as commands

        args = types.SimpleNamespace(
            remote="remote-a", local=False, project_dir=None, json=True,
        )
        entry = {"provisioned": True}
        output = io.StringIO()
        with mock.patch("sandbox.core._remote.get_remote", return_value=entry), \
                mock.patch("sandbox.core._remote.list_remote_instances",
                           return_value=[{"name": "preview-a", "label": "qa"}]), \
                mock.patch.object(commands, "collect_instance_rows") as local_rows, \
                contextlib.redirect_stdout(output):
            commands.cmd_instances({}, args)
        local_rows.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["remote"], "remote-a")

    def test_remote_inventory_omits_autologin_and_bearer_equivalent_fields(self):
        import sandbox.core._remote as remote

        response = types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "instances": [{
                "name": "preview-a", "label": "qa", "status": "ready",
                "url": "https://preview.example.test",
                "login_url": (
                    "https://preview.example.test/?sandbox_autologin=secret-token"
                ),
                "autologin_token": "secret-token",
                "bearer_token": "bearer-secret",
            }]}) + "\n",
            stderr="",
        )
        with mock.patch.object(remote, "remote_sb_path", return_value="/srv/sb"), \
                mock.patch.object(remote, "ssh_run", return_value=response):
            rows = remote.list_remote_instances({"ssh": "host"})

        self.assertEqual(rows, [{
            "name": "preview-a", "label": "qa", "status": "ready",
            "url": "https://preview.example.test",
        }])
        self.assertNotIn("secret-token", json.dumps(rows))
        self.assertNotIn("bearer-secret", json.dumps(rows))

    def test_remote_delete_preview_checks_the_name_before_any_delete(self):
        import sandbox.commands.instances_cmd as commands
        args = types.SimpleNamespace(action="delete", name="a" * 64, dry_run=True,
                                     remote="remote-a", local=False, json=True)
        with mock.patch("sandbox.core._remote.get_remote", return_value={"provisioned": True}), \
                mock.patch("sandbox.core._remote.delete_remote_instance") as delete, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            commands.cmd_instance({}, args)
        delete.assert_not_called()

    def test_remote_delete_requires_exact_name_and_yes(self):
        import sandbox.commands.instances_cmd as commands

        args = types.SimpleNamespace(
            action="delete", name="preview-a", yes=True,
            remote="remote-a", local=False,
        )
        entry = {"provisioned": True}
        with mock.patch("sandbox.core._remote.get_remote", return_value=entry), \
                mock.patch("sandbox.core._remote.delete_remote_instance") as delete, \
                contextlib.redirect_stdout(io.StringIO()):
            commands.cmd_instance({}, args)
        delete.assert_called_once_with(
            entry, "preview-a", creation_context=None, expected_incarnation=None)


class TestRemoteExecInstanceSelection(unittest.TestCase):
    def _target(self):
        return types.SimpleNamespace(kind="remote", project_root="/work/probe",
                                     workspace_label="default")

    def test_explicit_instance_for_another_project_is_refused_not_ignored(self):
        from sandbox.commands import runtime
        import sandbox.core._remote as remote

        args = types.SimpleNamespace(instance="lenzora-workspace-37a8eec1ce1968", json=True)
        output = io.StringIO()
        with mock.patch.object(remote, "deploy_target_slug", return_value="probe"), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as stop:
            runtime._require_matching_remote_instance(args, self._target())
        self.assertEqual(stop.exception.code, 2)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "remote_instance_mismatch")
        self.assertEqual(payload["resolved_instance"], "probe-workspace-37a8eec1ce1968")
        self.assertIn("--project-dir", payload["error"])

    def test_matching_instance_and_absent_selector_proceed(self):
        from sandbox.commands import runtime
        import sandbox.core._remote as remote

        with mock.patch.object(remote, "deploy_target_slug", return_value="probe"):
            runtime._require_matching_remote_instance(
                types.SimpleNamespace(instance="probe-workspace-37a8eec1ce1968", json=True),
                self._target())
            runtime._require_matching_remote_instance(
                types.SimpleNamespace(instance=None, json=True), self._target())


class TestStatusJsonRedaction(unittest.TestCase):
    def setUp(self):
        # The readiness gate (spec 063) has its own tests; these fixtures
        # resolve fake targets that must never reach live probes.
        for target in ("sandbox.readiness.gate.require_ready",
                       "sandbox.readiness.check.record_ensure"):
            patcher = mock.patch(target, return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)

    def _status_args(self):
        return types.SimpleNamespace(json=True, resolved_instance="fixture")

    def _capture_status(self, commands, cfg, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            commands.cmd_status(cfg, args)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        return json.loads(output.getvalue())

    def _capture_failed_status(self, commands, cfg, args, expected=1):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
                self.assertRaises(SystemExit) as raised:
            commands.cmd_status(cfg, args)
        self.assertEqual(raised.exception.code, expected)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        return json.loads(output.getvalue())

    def _run_remote_ensure_result(self, result):
        import sandbox.commands.lifecycle as commands
        from sandbox.core import _remote as remote

        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"},
            remote_name="fixture-remote", project_root="/tmp/project",
            workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        args = types.SimpleNamespace(
            remote="fixture-remote", local=False,
            project_dir="/tmp/project", workspace="default",
        )
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(commands, "_remote_ensure_reachability",
                                  return_value=None), \
                mock.patch.object(remote, "deploy_exact_working_tree",
                                  return_value={"target_path": "/srv/project"}), \
                mock.patch.object(remote, "prepare_remote_workspace",
                                  return_value="/srv/project-workspace"), \
                mock.patch.object(remote, "remote_sb_path",
                                  return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run_bounded", return_value=result):
            return commands._remote_lifecycle({}, args, "ensure")

    def test_status_json_sanitizer_removes_sensitive_keys_and_redacts_assignment(self):
        from sandbox.commands.lifecycle import _public_status_json

        payload = _public_status_json({
            "url": "https://fixture.test/health",
            "login_url": "https://fixture.test/?sandbox_autologin=fixture-secret",
            "nested": {
                "accessToken": "fixture-token",
                "detail": "open https://fixture.test/?sandbox_autologin=fixture-secret&view=health",
                "status": "ready",
            },
        })

        self.assertEqual(payload["url"], "https://fixture.test/health")
        self.assertEqual(payload["nested"]["status"], "ready")
        self.assertNotIn("login_url", payload)
        self.assertNotIn("accessToken", payload["nested"])
        self.assertEqual(
            payload["nested"]["detail"],
            "open https://fixture.test/?sandbox_autologin=%5BREDACTED%5D&view=health",
        )

    def test_status_json_redacts_nested_wordpress_runtime_data(self):
        import sandbox.commands.lifecycle as commands

        owner = {"root": "/tmp/wordpress-project", "label": "default", "url": "https://fixture.test"}
        service = mock.Mock()
        service.invoke.return_value = OperationResult(True, "status", owner["root"], "wordpress", {
            "status": "ready",
            "nested": {
                "login_url": "https://fixture.test/?sandbox_autologin=fixture-secret",
                "public_url": "https://fixture.test/wp-json/",
                "message": "resume at ?sandbox_autologin=fixture-secret&view=diagnostics",
                "mapping_diagnostics": [types.MappingProxyType({
                    "access_token": "fixture-token",
                    "url": "https://fixture.test/status",
                    "status": "ready",
                })],
            },
        })

        with mock.patch.object(commands, "_remote_lifecycle", return_value=None), \
                mock.patch.object(commands, "_core", return_value=types.SimpleNamespace(
                    registry_find_instance=lambda _name: owner)), \
                mock.patch.object(commands, "runtime_service", return_value=service), \
                mock.patch.object(commands, "resolve_instances", return_value={"fixture": {}}), \
                mock.patch.object(commands, "_is_herd_instance", return_value=False), \
                mock.patch.object(commands, "_instance_reachable", return_value=True), \
                mock.patch.object(commands, "php_extension_status", return_value=None):
            payload = self._capture_status(commands, {}, self._status_args())

        self.assertEqual(payload["url"], "https://fixture.test")
        self.assertEqual(payload["runtime"]["status"], "ready")
        self.assertEqual(payload["runtime"]["nested"]["public_url"], "https://fixture.test/wp-json/")
        self.assertNotIn("login_url", payload["runtime"]["nested"])
        mapping_diagnostic = payload["runtime"]["nested"]["mapping_diagnostics"][0]
        self.assertEqual(mapping_diagnostic["url"], "https://fixture.test/status")
        self.assertEqual(mapping_diagnostic["status"], "ready")
        self.assertNotIn("access_token", mapping_diagnostic)
        self.assertEqual(
            payload["runtime"]["nested"]["message"],
            "resume at ?sandbox_autologin=[REDACTED]&view=diagnostics",
        )
        self.assertNotIn("php_extensions", payload)
        self.assertNotIn("exit_code", payload)

    def test_status_json_redacts_generic_compose_runtime_data(self):
        import sandbox.commands.lifecycle as commands

        owner = {"root": "/tmp/compose-project", "kind": "compose", "label": "default"}
        service = mock.Mock()
        service.invoke.return_value = OperationResult(True, "status", owner["root"], "compose", {
            "url": "https://compose.fixture.test/health",
            "status": "healthy",
            "session_cookie": "fixture-cookie",
            "diagnostics": ["https://compose.fixture.test/?sandbox_autologin=fixture-secret#details"],
        })

        with mock.patch.object(commands, "_remote_lifecycle", return_value=None), \
                mock.patch.object(commands, "_core", return_value=types.SimpleNamespace(
                    registry_find_instance=lambda _name: owner)), \
                mock.patch.object(commands, "runtime_service", return_value=service):
            payload = self._capture_status(commands, {}, self._status_args())

        self.assertEqual(payload["url"], "https://compose.fixture.test/health")
        self.assertEqual(payload["status"], "healthy")
        self.assertNotIn("session_cookie", payload)
        self.assertEqual(
            payload["diagnostics"],
            ["https://compose.fixture.test/?sandbox_autologin=%5BREDACTED%5D"],
        )

    def test_status_json_redacts_remote_result(self):
        import sandbox.commands.lifecycle as commands

        remote_result = {
            "ok": True,
            "status": "ready",
            "url": "https://remote.fixture.test/status",
            "authorization": "Bearer fixture-secret",
            "output": "https://remote.fixture.test/?sandbox_autologin=fixture-secret&next=status",
        }
        with mock.patch.object(commands, "_remote_lifecycle", return_value=remote_result):
            payload = self._capture_status(commands, {}, self._status_args())

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["url"], "https://remote.fixture.test/status")
        self.assertNotIn("authorization", payload)
        self.assertEqual(
            payload["output"],
            "https://remote.fixture.test/?sandbox_autologin=%5BREDACTED%5D&next=status",
        )

    def test_status_text_redacts_remote_extension_report(self):
        import sandbox.commands.lifecycle as commands

        marker = "github_pat_" + "fixturecredentialvalue1234567890"
        remote_result = {
            "ok": True,
            "status": "ready",
            "php_extensions": {
                "ok": True,
                "desired": {"profile": "default", "catalog": {}},
                "observed": {"web": {"state": "ready", "php_version": marker}},
                "issues": [{"code": "plane_drift", "message": marker}],
            },
        }
        args = types.SimpleNamespace(json=False, resolved_instance="fixture", workspace="default")
        output = io.StringIO()
        with mock.patch.object(commands, "_remote_lifecycle", return_value=remote_result), \
                contextlib.redirect_stdout(output):
            commands.cmd_status({}, args)

        self.assertNotIn(marker, output.getvalue())
        self.assertIn("[REDACTED]", output.getvalue())

    def test_status_json_emits_one_document_before_matching_extension_exit(self):
        import sandbox.commands.lifecycle as commands

        remote_result = {
            "ok": False,
            "exit_code": 1,
            "php_extensions": {"ok": False, "exit_code": 1,
                               "issues": [{"code": "missing"}]},
        }
        with mock.patch.object(commands, "_remote_lifecycle", return_value=remote_result):
            payload = self._capture_failed_status(commands, {}, self._status_args())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], 1)
        self.assertEqual(payload["php_extensions"]["issues"][0]["code"], "missing")

    def test_status_json_preserves_remote_missing_instance_feasibility(self):
        import sandbox.commands.lifecycle as commands

        remote_result = {
            "ok": False,
            "status": "unavailable",
            "error": {
                "code": "remote_instance_unavailable",
                "message": "the selected remote workspace has no registered instance",
            },
            "feasibility": {
                "state": "blocked",
                "reason": "remote_instance_missing",
                "read_only": True,
                "mutation_required": True,
            },
        }
        with mock.patch.object(commands, "_remote_lifecycle", return_value=remote_result):
            payload = self._capture_failed_status(commands, {}, self._status_args())

        self.assertEqual(payload["error"]["code"], "remote_instance_unavailable")
        self.assertEqual(payload["status"], "unavailable")
        self.assertTrue(payload["feasibility"]["read_only"])
        self.assertTrue(payload["feasibility"]["mutation_required"])

    def test_status_text_explains_remote_missing_instance(self):
        import sandbox.commands.lifecycle as commands

        remote_result = {
            "ok": False,
            "exit_code": 1,
            "status": "unavailable",
            "error": {
                "code": "remote_instance_unavailable",
                "message": "the selected remote workspace has no registered instance",
            },
            "target": {"remote": "fixture-remote", "workspace": "preview"},
        }
        args = types.SimpleNamespace(
            json=False, resolved_instance="fixture", remote="fixture-remote",
            workspace="preview",
        )
        output = io.StringIO()
        with mock.patch.object(commands, "_remote_lifecycle", return_value=remote_result), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            commands.cmd_status({}, args)

        self.assertEqual(raised.exception.code, 1)
        rendered = output.getvalue()
        self.assertIn(
            "Remote workspace 'preview' on 'fixture-remote': unavailable "
            "(no registered Sandbox instance).",
            rendered,
        )
        self.assertIn(
            "./sb instances --remote fixture-remote --json",
            rendered,
        )
        self.assertNotIn("None: unavailable", rendered)

    def test_status_json_fails_closed_on_inconsistent_remote_zero_exit(self):
        import sandbox.commands.lifecycle as commands

        remote_result = {
            "ok": False,
            "exit_code": 0,
            "php_extensions": {"ok": False, "exit_code": 0,
                               "issues": [{"code": "plane_drift"}]},
        }
        with mock.patch.object(commands, "_remote_lifecycle", return_value=remote_result):
            payload = self._capture_failed_status(commands, {}, self._status_args())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], 1)

    def test_remote_nonzero_valid_status_json_is_forwarded(self):
        import sandbox.commands.lifecycle as commands
        import sandbox.core._remote as remote

        document = {"ok": False, "exit_code": 1,
                    "php_extensions": {"ok": False, "exit_code": 1,
                                       "issues": [{"code": "plane_drift"}]}}
        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        result = types.SimpleNamespace(returncode=1, stdout=json.dumps(document), stderr="")
        args = types.SimpleNamespace(remote="fixture-remote", local=False,
                                     project_dir="/tmp/project", workspace="default")
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(remote, "remote_workspace_path", return_value="/srv/project"), \
                mock.patch.object(remote, "remote_sb_path", return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run", return_value=result):
            forwarded = commands._remote_lifecycle({}, args, "status")
        self.assertFalse(forwarded["ok"])
        self.assertEqual(forwarded["exit_code"], 1)
        self.assertEqual(forwarded["php_extensions"], document["php_extensions"])

    def test_remote_missing_instance_status_is_typed_read_only_unavailability(self):
        import sandbox.commands.lifecycle as commands
        import sandbox.core._remote as remote

        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"},
            remote_name="fixture-remote", project_root="/tmp/project",
            workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        result = types.SimpleNamespace(
            returncode=1, stdout="",
            stderr=(
                "error: no sandbox instance for project directory "
                "/srv/sandbox/deploy-src/project-workspace; run `sb ensure ...`\n"
            ),
        )
        args = types.SimpleNamespace(
            remote="fixture-remote", local=False, project_dir="/tmp/project",
            workspace="default",
        )
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(remote, "remote_workspace_path",
                                  return_value="/srv/project"), \
                mock.patch.object(remote, "remote_sb_path",
                                  return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run", return_value=result):
            observed = commands._remote_lifecycle({}, args, "status")

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["status"], "unavailable")
        self.assertEqual(observed["error"]["code"], "remote_instance_unavailable")
        self.assertEqual(observed["feasibility"], {
            "state": "blocked",
            "reason": "remote_instance_missing",
            "read_only": True,
            "mutation_required": True,
        })
        self.assertEqual(observed["target"], {
            "remote": "fixture-remote", "workspace": "default",
        })
        self.assertNotIn("/srv/sandbox", json.dumps(observed))

    def test_direct_remote_instance_status_uses_explicit_inner_selector(self):
        import sandbox.commands.lifecycle as commands
        import sandbox.core._remote as remote

        result = types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "instance": "remote-instance",
                               "status": "ready"}),
            stderr="",
        )
        args = types.SimpleNamespace(
            remote="fixture-remote", local=False, instance="remote-instance",
            project_dir=None, workspace=None, refresh=True,
        )
        with mock.patch.object(remote, "get_remote", return_value={
                    "provisioned": True, "capabilities": ["job.exec"],
                }), \
                mock.patch.object(remote, "remote_sb_path",
                                  return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run", return_value=result) as ssh_run:
            observed = commands._remote_lifecycle({}, args, "status")

        command = ssh_run.call_args.args[1]
        self.assertIn("/srv/sandbox/sb status --local --instance remote-instance", command)
        self.assertIn("--json", command)
        self.assertIn("--refresh", command)
        self.assertEqual(observed["instance"], "remote-instance")
        self.assertEqual(observed["target"], {
            "remote": "fixture-remote", "instance": "remote-instance",
        })

    def test_remote_observation_child_uses_staged_root_and_not_outer_label(self):
        """Outer workspace labels must not select an inner instance."""
        import sandbox.commands.lifecycle as commands
        import sandbox.core._remote as remote

        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="outer-workspace",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        for action, stdout in (
            ("status", json.dumps({"ok": True, "status": "ready"})),
            ("logs", "wp: ready\n"),
        ):
            args = types.SimpleNamespace(
                remote="fixture-remote", local=False, project_dir="/tmp/project",
                workspace="outer-workspace",
            )
            result = types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")
            with self.subTest(action=action), \
                    mock.patch("sandbox.application.context.durable_job_dependencies",
                               return_value={"target_service": service}), \
                    mock.patch.object(remote, "remote_workspace_path",
                                      return_value="/srv/staged-project"), \
                    mock.patch.object(remote, "remote_sb_path",
                                      return_value="/srv/sandbox/sb"), \
                    mock.patch.object(remote, "ssh_run", return_value=result) as ssh_run:
                observed = commands._remote_lifecycle({}, args, action)

            command = ssh_run.call_args.args[1]
            self.assertEqual(
                command.split()[:5],
                ["/srv/sandbox/sb", action, "--local", "--project-dir", "/srv/staged-project"],
            )
            self.assertNotIn("--workspace", command)
            self.assertNotIn("--label", command)
            if action == "status":
                self.assertIn("--json", command)
                self.assertEqual(observed["status"], "ready")
            else:
                self.assertEqual(observed["output"], stdout)

    def test_remote_logs_forward_bounded_snapshot_options_and_follow_opt_in(self):
        import sandbox.commands.lifecycle as commands
        import sandbox.core._remote as remote

        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="outer-workspace",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        args = types.SimpleNamespace(
            remote="fixture-remote", local=False, project_dir="/tmp/project",
            workspace="outer-workspace", lines=75, since="2026-08-26T00:00:00Z",
            follow=True,
        )
        result = types.SimpleNamespace(returncode=0, stdout="wp: ready\n", stderr="")
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(remote, "remote_workspace_path",
                                  return_value="/srv/staged-project"), \
                mock.patch.object(remote, "remote_sb_path",
                                  return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run", return_value=result) as ssh_run:
            commands._remote_lifecycle({}, args, "logs")
        command = ssh_run.call_args.args[1]
        self.assertIn("logs --local --project-dir /srv/staged-project --lines 75", command)
        self.assertIn("--since 2026-08-26T00:00:00Z --follow", command)

    def test_remote_ensure_requests_json_and_returns_instance_record(self):
        """Remote ensure must carry the instance record, not a bare ok flag.

        Without `--json` on the remote command the VPS prints human text, the
        parser finds no document, and every caller (the MCP server, project
        `sb ensure --json` consumers) loses the URL.
        """
        import sandbox.commands.lifecycle as commands
        from sandbox.core import _remote as remote

        record = {"ok": True, "instance": "fixture-master", "url": "http://localhost:8201",
                  "wordpress_port": 8201}
        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        result = types.SimpleNamespace(returncode=0, stdout=json.dumps(record), stderr="")
        args = types.SimpleNamespace(remote="fixture-remote", local=False,
                                     project_dir="/tmp/project", workspace="default")
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(commands, "_remote_ensure_reachability",
                                  return_value=None), \
                mock.patch.object(remote, "deploy_exact_working_tree",
                                  return_value={"target_path": "/srv/project"}), \
                mock.patch.object(remote, "check_reachable_diagnostic",
                                  return_value={"reachable": True}), \
                mock.patch.object(remote, "prepare_remote_workspace",
                                  return_value="/srv/project-workspace"), \
                mock.patch.object(remote, "remote_sb_path", return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run_bounded",
                                  return_value=result) as ssh_run:
            ensured = commands._remote_lifecycle({}, args, "ensure")
        command = ssh_run.call_args.args[1]
        self.assertIn("--json", command)
        self.assertIn("--label default", command)
        self.assertIn("--create", command)
        self.assertEqual(ensured["url"], "http://localhost:8201")
        self.assertEqual(ensured["instance"], "fixture-master")
        self.assertEqual(ensured["target"]["remote"], "fixture-remote")

    def test_remote_ensure_empty_output_is_a_typed_failure(self):
        import sandbox.commands.lifecycle as commands
        from sandbox.core import _remote as remote

        target = types.SimpleNamespace(
            kind="remote", remote={"ssh": "fixture.invalid"}, remote_name="fixture-remote",
            project_root="/tmp/project", workspace_label="default",
        )
        service = types.SimpleNamespace(resolve=lambda _request: target)
        result = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        args = types.SimpleNamespace(remote="fixture-remote", local=False,
                                     project_dir="/tmp/project", workspace="default")
        with mock.patch("sandbox.application.context.durable_job_dependencies",
                        return_value={"target_service": service}), \
                mock.patch.object(commands, "_remote_ensure_reachability",
                                  return_value=None), \
                mock.patch.object(remote, "deploy_exact_working_tree",
                                  return_value={"target_path": "/srv/project"}), \
                mock.patch.object(remote, "check_reachable_diagnostic",
                                  return_value={"reachable": True}), \
                mock.patch.object(remote, "prepare_remote_workspace",
                                  return_value="/srv/project-workspace"), \
                mock.patch.object(remote, "remote_sb_path", return_value="/srv/sandbox/sb"), \
                mock.patch.object(remote, "ssh_run_bounded", return_value=result):
            ensured = commands._remote_lifecycle({}, args, "ensure")
        self.assertFalse(ensured["ok"])
        self.assertEqual(ensured["error"]["code"], "remote_empty_output")
        self.assertEqual(ensured["target"]["remote"], "fixture-remote")

    def test_remote_ensure_nonzero_prefers_structured_stdout_to_warning_stderr(self):
        result = types.SimpleNamespace(
            returncode=23,
            stdout=json.dumps({
                "ok": False,
                "error": {
                    "code": "wordpress_download_failed",
                    "message": "WordPress archive could not be installed",
                },
            }),
            stderr="Warning: Failed to find WordPress version. Please cleanup files manually.\n",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["error"], {
            "code": "wordpress_download_failed",
            "message": "WordPress archive could not be installed",
        })
        self.assertEqual(observed["exit_code"], 23)
        self.assertEqual(
            observed["transport"]["stderr"],
            "Warning: Failed to find WordPress version. Please cleanup files manually.",
        )

    def test_remote_ensure_nonzero_invalid_stdout_returns_typed_redacted_fallback(self):
        secret = "github_pat_" + "a" * 30
        result = types.SimpleNamespace(
            returncode=17,
            stdout="not-json\n",
            stderr=f"controller failed token={secret}\n",
        )

        observed = self._run_remote_ensure_result(result)
        serialized = json.dumps(observed)

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["error"]["code"], "remote_invalid_output")
        self.assertEqual(observed["exit_code"], 17)
        self.assertIn("[REDACTED]", observed["transport"]["stderr"])
        self.assertNotIn(secret, serialized)
        self.assertNotIn("not-json", serialized)

    def test_remote_ensure_rejects_non_finite_json_constants(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                observed = self._run_remote_ensure_result(types.SimpleNamespace(
                    returncode=7,
                    stdout=(
                        '{"ok":false,"error":{"code":"inner_failure",'
                        '"message":"safe"},"value":' + constant + '}'
                    ),
                    stderr="",
                ))
                self.assertEqual(observed["error"]["code"],
                                 "remote_invalid_output")
                self.assertEqual(observed["exit_code"], 7)

    def test_remote_ensure_classifies_capture_overflow_before_partial_json(self):
        result = types.SimpleNamespace(
            returncode=125,
            stdout=json.dumps({
                "ok": False,
                "error": {"code": "inner_failure", "message": "partial"},
            }),
            stderr="process output limit exceeded; completion is unknown",
            stdout_truncated=True,
            stderr_truncated=False,
            termination_reason="output_overflow",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertEqual(observed["error"]["code"], "remote_output_too_large")
        self.assertIn("completion is unknown", observed["error"]["message"])
        self.assertEqual(observed["exit_code"], 125)
        self.assertNotIn("inner_failure", json.dumps(observed))

    def test_remote_ensure_classifies_capture_timeout_as_unknown_completion(self):
        result = types.SimpleNamespace(
            returncode=124,
            stdout="",
            stderr="process timed out",
            stdout_truncated=False,
            stderr_truncated=False,
            termination_reason="timeout",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertEqual(observed["error"]["code"], "remote_timeout")
        self.assertIn("completion is unknown", observed["error"]["message"])
        self.assertEqual(observed["exit_code"], 124)

    def test_remote_ensure_names_ssh_failures(self):
        cases = (
            (
                "Permission denied (publickey).",
                "remote_authentication_failed",
                "inspect",
            ),
            (
                "ssh: Could not resolve hostname x: nodename nor servname provided",
                "remote_unreachable",
                "inspect",
            ),
            (
                "ssh: connect to host x port 22: Connection refused",
                "remote_unreachable",
                "inspect",
            ),
            (
                "ssh: connect to host x port 22: No route to host",
                "remote_unreachable",
                "inspect",
            ),
            (
                "client_loop: send disconnect: Broken pipe",
                "remote_connection_lost",
                "completion is unknown",
            ),
            (
                "",
                "remote_connection_lost",
                "completion is unknown",
            ),
        )
        for stderr, expected_code, expected_message_substr in cases:
            with self.subTest(stderr=stderr, expected_code=expected_code):
                result = types.SimpleNamespace(
                    returncode=255,
                    stdout="",
                    stderr=stderr,
                )
                observed = self._run_remote_ensure_result(result)
                self.assertFalse(observed["ok"])
                self.assertEqual(observed["error"]["code"], expected_code)
                self.assertIn(expected_message_substr, observed["error"]["message"])
                self.assertEqual(observed["exit_code"], 255)

    def test_remote_ensure_typed_child_failure_outranks_ssh_status(self):
        result = types.SimpleNamespace(
            returncode=255,
            stdout=json.dumps({
                "ok": False,
                "error": {"code": "inner_failure", "message": "safe detail"},
            }),
            stderr="Connection reset",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["error"]["code"], "inner_failure")
        self.assertEqual(observed["exit_code"], 255)

    def test_remote_ensure_garbage_output_with_ssh_status_is_connection_lost(self):
        result = types.SimpleNamespace(
            returncode=255,
            stdout="partial not json",
            stderr="",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["error"]["code"], "remote_connection_lost")
        self.assertIn("completion is unknown", observed["error"]["message"])
        self.assertEqual(observed["exit_code"], 255)

    def test_remote_ensure_never_claims_the_command_did_not_run(self):
        # Stderr cannot prove when a failure happened: a remote command can print
        # these words itself and exit 255, and deployment ran before it anyway.
        for stderr in ("Permission denied (publickey).", "ssh: connect to host x port 22: Connection refused",
                       "client_loop: send disconnect: Broken pipe"):
            with self.subTest(stderr=stderr):
                observed = self._run_remote_ensure_result(types.SimpleNamespace(
                    returncode=255, stdout="", stderr=stderr, stdout_truncated=False,
                    stderr_truncated=False, termination_reason="exited"))
                self.assertNotIn("did not run", observed["error"]["message"])
                self.assertIn("inspect", observed["error"]["message"])

    def test_remote_ensure_overflow_with_ssh_status_stays_overflow(self):
        observed = self._run_remote_ensure_result(types.SimpleNamespace(
            returncode=255, stdout="x", stderr="Permission denied", stdout_truncated=True,
            stderr_truncated=False, termination_reason="output_overflow"))
        self.assertEqual(observed["error"]["code"], "remote_output_too_large")

    def test_remote_ensure_nonssh_empty_output_is_unchanged(self):
        result = types.SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["error"]["code"], "remote_empty_output")
        self.assertEqual(observed["exit_code"], 1)

    def test_remote_ensure_timeout_with_ssh_status_stays_timeout(self):
        result = types.SimpleNamespace(
            returncode=255,
            stdout="",
            stderr="process timed out",
            stdout_truncated=False,
            stderr_truncated=False,
            termination_reason="timeout",
        )

        observed = self._run_remote_ensure_result(result)

        self.assertFalse(observed["ok"])
        self.assertEqual(observed["error"]["code"], "remote_timeout")
        self.assertIn("completion is unknown", observed["error"]["message"])
        self.assertEqual(observed["exit_code"], 255)

    def test_remote_ensure_rejects_multiple_and_oversized_json_documents(self):
        failure = json.dumps({
            "ok": False,
            "error": {"code": "inner_failure", "message": "safe detail"},
        })
        cases = (
            (failure + "\n" + failure + "\n", "remote_invalid_output"),
            (" " * (64 * 1024) + failure, "remote_output_too_large"),
        )
        for stdout, code in cases:
            with self.subTest(code=code):
                observed = self._run_remote_ensure_result(types.SimpleNamespace(
                    returncode=9, stdout=stdout, stderr="",
                ))
                self.assertFalse(observed["ok"])
                self.assertEqual(observed["error"]["code"], code)
                self.assertEqual(observed["exit_code"], 9)

    def test_remote_ensure_never_forwards_raw_traceback(self):
        secret = "sk-proj-" + "b" * 24
        result = types.SimpleNamespace(
            returncode=4,
            stdout="",
            stderr=(
                "Traceback (most recent call last):\n"
                "  File \"/srv/private/controller.py\", line 1, in <module>\n"
                f"RuntimeError: authorization=Bearer {secret}\n"
            ),
        )

        observed = self._run_remote_ensure_result(result)
        serialized = json.dumps(observed)

        self.assertEqual(observed["error"]["code"], "remote_empty_output")
        self.assertEqual(observed["transport"]["stderr"],
                         "remote stderr omitted (traceback)")
        self.assertNotIn("Traceback", serialized)
        self.assertNotIn("controller.py", serialized)
        self.assertNotIn(secret, serialized)

if __name__ == "__main__":
    unittest.main()


class TestWorkspaceOwnershipRepairCommand(unittest.TestCase):
    def _run(self, service_result, *, json_output=False):
        import sandbox.commands.runtime as commands

        service = mock.Mock()
        if isinstance(service_result, Exception):
            service.invoke.side_effect = service_result
        else:
            service.invoke.return_value = service_result
        args = types.SimpleNamespace(
            project_dir="/work/ws", repair_workspace_ownership=True, label=None,
            timeout=9999, json=json_output, command=[])
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(commands, "runtime_service", return_value=service), \
                mock.patch.object(commands, "_core", return_value=types.SimpleNamespace(
                    find_project_root=lambda path: path)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                commands.cmd_exec({}, args)
            except SystemExit as exc:
                code = exc.code
        return service, code, out.getvalue(), err.getvalue()

    def test_repair_invokes_the_bounded_operation_and_reports_one_line(self):
        service, code, out, err = self._run(OperationResult(
            True, "ownership_repair", "/work/ws", "compose",
            {"repaired": True, "targets": ["/work"]}))
        request = service.invoke.call_args.args[0]
        self.assertEqual((request.operation, request.label, request.project_root),
                         ("ownership_repair", "default", "/work/ws"))
        self.assertEqual(request.arguments["timeout"], 600)
        self.assertEqual((code, out), (0, ""))
        self.assertIn("workspace ownership repair: repaired", err)

    def test_repair_failure_is_reported_and_exits_nonzero_without_raising(self):
        for result in (RuntimeError("docker missing"), OperationResult(
                False, "ownership_repair", "/work/ws", "compose",
                {"repaired": False, "reason": {"code": "ownership_repair_failed"}})):
            with self.subTest(result=type(result).__name__):
                _, code, _, err = self._run(result)
                self.assertEqual(code, 1)
                self.assertIn("workspace ownership repair: failed", err)

    def test_runtime_without_the_capability_is_a_skip(self):
        _, code, out, _ = self._run(RejectingService().invoke(
            types.SimpleNamespace(operation="ownership_repair")), json_output=True)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual((payload["ok"], payload["reason"]["code"]),
                         (True, "unsupported_capability"))
