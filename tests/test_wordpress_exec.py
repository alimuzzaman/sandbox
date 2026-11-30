from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from sandbox.application.context import runtime_service
from sandbox.runtimes.base import OperationRequest


class WordPressExecTests(unittest.TestCase):
    def test_exec_dispatches_argv_to_wp_and_preserves_child_result(self):
        import sandbox_core as sc
        for code in (0, 23):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
                    mock.patch.object(sc, "load_project_config", return_value={
                        "kind": "wordpress", "root": "/project",
                        "wordpressRuntime": {"mode": "compose", "adapter": "compose"}}), \
                    mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
                    mock.patch("sandbox.core.compose", return_value=SimpleNamespace(
                        returncode=code, stdout="child stdout\n", stderr="child stderr\n")) as compose:
                service = runtime_service({})
                self.assertIsNone(service.check("/project", "compose.exec"))
                result = service.invoke(OperationRequest("/project", "exec", arguments={
                    "argv": ["php", "-r", "echo 'argv with spaces';"], "timeout": 45}))
            self.assertEqual(result.ok, code == 0)
            self.assertEqual(result.project_kind, "wordpress")
            self.assertEqual(result.data["exit_code"], code)
            self.assertEqual(result.data["stdout"], "child stdout\n")
            self.assertEqual(result.data["stderr"], "child stderr\n")
            compose.assert_called_once_with("exec", "-T", "wp", "php", "-r",
                "echo 'argv with spaces';", instance="wp-unit", check=False, capture=True, timeout=45)

    def test_exec_without_registered_instance_never_calls_compose(self):
        import sandbox_core as sc
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
                mock.patch.object(sc, "load_project_config", return_value={
                    "kind": "wordpress", "wordpressRuntime": {"mode": "compose", "adapter": "compose"}}), \
                mock.patch.object(sc, "registry_get", return_value=None), \
                mock.patch("sandbox.core.compose") as compose:
            result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={"argv": ["true"]}))
        self.assertFalse(result.ok)
        compose.assert_not_called()
