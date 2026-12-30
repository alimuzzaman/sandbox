import argparse
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.commands import lifecycle
from sandbox.runtimes.base import OperationError, OperationResult


class TestUpJson(unittest.TestCase):
    def test_parser_accepts_json(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        lifecycle.configure_parser(sub)

        args = parser.parse_args(["up", "--json"])

        self.assertTrue(args.json)

    def test_generic_compose_success_is_one_json_document(self):
        output = io.StringIO()
        owner = {"kind": "compose", "root": "/tmp/demo", "label": "default"}
        result = OperationResult(
            True, "start", "/tmp/demo", "compose", {"url": "http://demo.local"},
        )
        args = SimpleNamespace(resolved_instance="demo", json=True)
        with patch.object(lifecycle, "_core", return_value=SimpleNamespace(
                registry_find_instance=lambda _name: owner)), \
             patch.object(lifecycle, "runtime_service") as runtime, \
             contextlib.redirect_stdout(output):
            def invoke_with_progress(*_args):
                print("runtime progress")
                return result

            runtime.return_value.invoke.side_effect = invoke_with_progress
            lifecycle.cmd_up({}, args)

        self.assertEqual(len(output.getvalue().splitlines()), 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload, {
            "command": "up",
            "instance": "demo",
            "ok": True,
            "runtime": "compose",
            "url": "http://demo.local",
        })

    def test_generic_operation_error_is_one_redacted_json_failure(self):
        output = io.StringIO()
        errors = io.StringIO()
        owner = {"kind": "compose", "root": "/tmp/demo", "label": "default"}
        args = SimpleNamespace(resolved_instance="demo", json=True)
        result = OperationError(
            "runtime_unavailable",
            "start failed token=super-secret " + ("x" * 1000),
            project_kind="compose",
        )
        with patch.object(lifecycle, "_core", return_value=SimpleNamespace(
                registry_find_instance=lambda _name: owner)), \
             patch.object(lifecycle, "runtime_service") as runtime, \
             contextlib.redirect_stdout(output), \
             contextlib.redirect_stderr(errors), \
             self.assertRaises(SystemExit) as raised:
            runtime.return_value.invoke.return_value = result
            lifecycle.cmd_up({}, args)

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["error"]["code"], "runtime_unavailable")
        self.assertIn("[REDACTED]", payload["error"]["message"])
        self.assertNotIn("super-secret", output.getvalue())
        self.assertLessEqual(len(payload["error"]["message"]), 500)

    def test_generic_failed_result_is_one_typed_json_failure(self):
        output = io.StringIO()
        errors = io.StringIO()
        owner = {"kind": "compose", "root": "/tmp/demo", "label": "default"}
        args = SimpleNamespace(resolved_instance="demo", json=True)
        result = OperationResult(False, "start", "/tmp/demo", "compose", {
            "mutated": False,
            "error": {"code": "stale_container_network", "message": "network is missing"},
            "recovery": {"command": "./sb down --instance demo && ./sb up --instance demo"},
        })
        with patch.object(lifecycle, "_core", return_value=SimpleNamespace(
                registry_find_instance=lambda _name: owner)), \
             patch.object(lifecycle, "runtime_service") as runtime, \
             contextlib.redirect_stdout(output), \
             contextlib.redirect_stderr(errors), \
             self.assertRaises(SystemExit) as raised:
            runtime.return_value.invoke.return_value = result
            lifecycle.cmd_up({}, args)

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["error"]["code"], "stale_container_network")
        self.assertFalse(payload["mutated"])
        self.assertEqual(
            payload["recovery"]["command"],
            "./sb down --instance demo && ./sb up --instance demo",
        )

    def test_up_json_remains_parseable_across_file_and_network_retries(self):
        def failed(text):
            return SimpleNamespace(returncode=1, stdout="", stderr=text)
        calls = []

        def alternating(*args, **_kwargs):
            # The file disappears again before every second start.
            self.assertLess(len(calls), 10, "the recoveries repeat")
            calls.append(args)
            if len(calls) % 2:
                path.unlink(missing_ok=True)
                return failed(f"open {path}: no such file or directory")
            return failed("network sandbox-demo_default not found")

        def render(_cfg):
            print("rendering progress")
            path.write_text("services: {}\n")

        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo.yml"
            with patch.object(lifecycle, "compose", side_effect=alternating), \
                 patch.object(lifecycle, "compose_file", return_value=path), \
                 patch.object(lifecycle, "load_config", return_value={}), \
                 patch.object(lifecycle, "write_compose_files", side_effect=render) as rendered, \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                 self.assertRaises(SystemExit):
                lifecycle._compose_up("demo", ("wp",), quiet=True, json_output=True)

        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "compose_up_failed")
        rendered.assert_called_once()
        self.assertEqual(len(calls), 3)
        self.assertEqual(["--force-recreate" in call for call in calls], [False, False, True])


if __name__ == "__main__":
    unittest.main()
