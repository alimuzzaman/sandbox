import json
import hashlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.config.compose import ComposeSchemaProvider


class ComposeDeclaredTests(unittest.TestCase):
    def test_declared_mode_is_preserved_without_script_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "compose.yml").write_text("services: {test: {image: node}}\n")
            (root / "sandbox.config.json").write_text(json.dumps({
                "kind": "compose", "compose": {"file": "compose.yml", "service": "test", "internal_port": 3000, "health_path": "/"},
                "tests": {"modes": {"fast": {"argv": ["pnpm", "test:fast"]}}},
            }))
            result = ComposeSchemaProvider().resolve(root)
        self.assertEqual(result["tests"]["modes"]["fast"]["argv"], ["pnpm", "test:fast"])

    def test_rejects_empty_declared_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "compose.yml").touch()
            (root / "sandbox.config.json").write_text(json.dumps({
                "compose": {"file": "compose.yml", "service": "test", "internal_port": 3000, "health_path": "/"},
                "tests": {"modes": {"fast": {"argv": []}}},
            }))
            with self.assertRaisesRegex(ValueError, "non-empty argv"):
                ComposeSchemaProvider().resolve(root)

    def test_declared_mode_submits_exact_argv_to_remote_workspace(self):
        import sandbox.commands.debug as debug

        captured = {}
        args = SimpleNamespace(project_dir="/fixture", label=None, mode="fast",
                               provision_only=False, local=False, remote="scaleway-sandbox",
                               workspace=["lenzora-test"], timeout=1200,
                               output_profile="smart", json=True, passthrough=[])

        class RegistryFacade:
            ConfigError = ValueError

            @staticmethod
            def load_project_config(_path, label=None):
                return {"kind": "compose", "root": "/fixture",
                        "tests": {"modes": {"fast": {"argv": ["pnpm", "test:fast"]}}}}

        target = SimpleNamespace(kind="remote", project_root="/fixture",
                                 workspace_label="lenzora-test", remote_name="scaleway-sandbox",
                                 sources={"identity": "project:compose"})

        def resolve(request):
            captured["request"] = request
            return target

        def accept(submission):
            captured["submission"] = submission
            return {"ok": True, "job_id": "job-1"}

        output = StringIO()
        with patch.object(debug, "_core", return_value=RegistryFacade()), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=resolve),
                }), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport.submit", side_effect=accept):
            with redirect_stdout(output):
                debug.cmd_test({}, args)

        self.assertEqual(captured["request"].required_capability, "job.exec")
        self.assertFalse(captured["request"].allow_inferred_remote)
        self.assertEqual(captured["submission"].argv, ("pnpm", "test:fast"))
        self.assertEqual(captured["submission"].workspace_label, "lenzora-test")
        self.assertEqual(captured["submission"].project_identity, "project:compose")
        self.assertEqual(
            captured["submission"].source.identity,
            "sha256:" + hashlib.sha256("/fixture".encode()).hexdigest(),
        )
        self.assertEqual(json.loads(output.getvalue())["job_id"], "job-1")

    def test_a_remote_run_carries_the_selected_config_file(self):
        import sandbox.commands.debug as debug
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "e2e").mkdir()
            (root / "e2e/sandbox.config.json").write_text("{}")
            args = SimpleNamespace(project_dir=str(root), label=None, mode="fast",
                                   provision_only=False, local=False, remote="box",
                                   workspace=["qa"], timeout=1200, output_profile="smart",
                                   json=True, passthrough=[],
                                   config_file="e2e/sandbox.config.json")

            class RegistryFacade:
                ConfigError = ValueError

                @staticmethod
                def load_project_config(_path, label=None, config_file=None):
                    return {"kind": "compose", "root": str(root),
                            "tests": {"modes": {"fast": {"argv": ["pnpm", "test"]}}}}

            target = SimpleNamespace(kind="remote", project_root=str(root), workspace_label="qa",
                                     remote_name="box", sources={"identity": "project:compose"})
            submissions = []
            with patch.object(debug, "_core", return_value=RegistryFacade()), \
                    patch("sandbox.application.context.durable_job_dependencies", return_value={
                        "target_service": SimpleNamespace(resolve=lambda _request: target)}), \
                    patch("sandbox.transports.remote_jobs.RemoteJobTransport.submit",
                          side_effect=lambda value: submissions.append(value) or {
                              "ok": True, "job_id": "job-1"}), \
                    redirect_stdout(StringIO()):
                debug.cmd_test({}, args)
        self.assertEqual(submissions[0].config_file, "e2e/sandbox.config.json")

    def test_cmd_test_disallows_inferred_remote_when_remote_omitted(self):
        import sandbox.commands.debug as debug

        captured = {}
        args = SimpleNamespace(project_dir="/fixture", label=None, mode="fast",
                               provision_only=False, local=False, remote=None,
                               workspace=[None], timeout=1200,
                               output_profile="smart", json=True, passthrough=[])

        class RegistryFacade:
            ConfigError = ValueError

            @staticmethod
            def load_project_config(_path, label=None):
                return {"kind": "compose", "root": "/fixture",
                        "tests": {"modes": {"fast": {"argv": ["pnpm", "test:fast"]}}}}

        target = SimpleNamespace(kind="local", project_root="/fixture",
                                 workspace_label=None, remote_name=None,
                                 sources={"identity": "project:compose"})

        def resolve(request):
            captured["request"] = request
            return target

        with patch.object(debug, "_core", return_value=RegistryFacade()), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=resolve),
                }), \
                patch.object(debug, "_local_test_entry", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                debug.cmd_test({}, args)

        self.assertFalse(captured["request"].allow_inferred_remote)
        self.assertIsNone(captured["request"].required_capability)

    def test_local_declared_mode_prints_complete_adapter_output(self):
        import sandbox.commands.debug as debug
        from sandbox.runtimes.base import OperationResult

        args = SimpleNamespace(project_dir="/fixture", label=None, mode="fast",
                               local=True, remote=None, workspace=[None],
                               timeout=1200, json=False, passthrough=[])
        stdout = "test-start\n" + "x" * 12000 + "\ntest-end\n"
        class RegistryFacade:
            ConfigError = ValueError

            @staticmethod
            def load_project_config(_path, label=None):
                return {"kind": "compose", "root": "/fixture",
                        "tests": {"modes": {"fast": {"argv": ["pnpm", "test:fast"]}}}}

        service = SimpleNamespace(invoke=lambda request: OperationResult(
            True, request.operation, request.project_root, "compose", {"output": stdout}))
        target = SimpleNamespace(kind="local", project_root="/fixture")
        output = StringIO()
        with patch.object(debug, "_core", return_value=RegistryFacade()), \
                patch.object(debug, "_local_test_entry", return_value={"label": "default"}), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda request: target),
                }), \
                patch("sandbox.application.context.runtime_service", return_value=service), \
                redirect_stdout(output):
            debug.cmd_test({}, args)
        self.assertEqual(output.getvalue(), stdout)

    def test_local_declared_mode_failure_preserves_streams_and_exit_status(self):
        import sandbox.commands.debug as debug
        from sandbox.runtimes.base import OperationResult

        args = SimpleNamespace(project_dir="/fixture", label=None, mode="fast",
                               local=True, remote=None, workspace=[None],
                               timeout=1200, json=False, passthrough=[])

        class RegistryFacade:
            ConfigError = ValueError

            @staticmethod
            def load_project_config(_path, label=None):
                return {"kind": "compose", "root": "/fixture",
                        "tests": {"modes": {"fast": {"argv": ["pnpm", "test:fast"]}}}}

        target = SimpleNamespace(kind="local", project_root="/fixture")
        for child_status, expected in ((7, 7), (124, 124), (0, 1), (-1, 129),
                                       (True, 1), (None, 1), ("7", 1)):
            with self.subTest(child_status=child_status):
                service = SimpleNamespace(invoke=lambda request: OperationResult(
                    False, request.operation, request.project_root, "compose",
                    {"stdout": "test output\n", "stderr": "test error\n",
                     "exit_code": child_status, "reason": {"code": "compose_exec_failed"}}))
                stdout, stderr = StringIO(), StringIO()
                with patch.object(debug, "_core", return_value=RegistryFacade()), \
                        patch.object(debug, "_local_test_entry", return_value={"label": "default"}), \
                        patch("sandbox.application.context.durable_job_dependencies", return_value={
                            "target_service": SimpleNamespace(resolve=lambda request: target),
                        }), \
                        patch("sandbox.application.context.runtime_service", return_value=service), \
                        redirect_stdout(stdout), redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        debug.cmd_test({}, args)
                self.assertEqual(caught.exception.code, expected)
                self.assertEqual(stdout.getvalue(), "test output\n")
                self.assertEqual(stderr.getvalue(), "test error\n")
