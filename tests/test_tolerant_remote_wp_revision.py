"""Cross-version contracts for the tolerant remote WP-CLI revision reader.

A migrated runtime serves ``/wp-cli`` to a controller on another revision when
that controller declares a control protocol the runtime serves, unless strict
mode is requested. An older pinned controller, which sends only
``expected_runtime_revision``, keeps the exact-revision behaviour.

The server half needs the MCP venv's dependencies (see
``tests/test_server_transport.py``); under ``.cli-venv`` those classes skip and
the controller half still runs.
"""
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.core import _remote
from sandbox.remote_runtime.protocol import (
    CONTROL_PROTOCOL_OLDEST_SERVED, CONTROL_PROTOCOL_SPOKEN, local_protocol,
)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp" / "wp-server"))
os.environ.setdefault("SANDBOX_ROOT", str(ROOT))

try:
    import server  # noqa: E402
except ImportError as exc:
    server = None
    SKIP_REASON = f"mcp/wp-server dependencies are not importable here ({exc})"
else:
    SKIP_REASON = ""
needs_server = unittest.skipIf(server is None, SKIP_REASON)

SERVER_REV = "a" * 24
OTHER_REV = "d" * 24
MARKER = "b" * 24
SERVED = local_protocol().encode()


def _base(**extra) -> dict:
    payload = {
        "schema_version": 1, "action": "wp_cli", "project_slug": "project",
        "label": "default", "argv": ["option", "get", "siteurl"], "timeout_seconds": 7,
        "expected_runtime_revision": SERVER_REV, "expected_ownership_marker": MARKER,
    }
    payload.update(extra)
    return payload


@needs_server
@patch.dict(os.environ, {
    "SANDBOX_REMOTE_MCP_RUNTIME_REVISION": SERVER_REV,
    "SANDBOX_REMOTE_MCP_MARKER": MARKER,
    "SANDBOX_HOME": "/srv/sandbox",
}, clear=False)
class TestMigratedServerRevisionReader(unittest.TestCase):
    def _call(self, payload):
        registry = types.SimpleNamespace(load_project_config=lambda path, label=None: {
            "root": path, "kind": "wordpress", "slug": "project",
        })
        with patch("server._run_remote_wp_process", return_value={
            "status": "complete", "exit_code": 0, "error_code": None,
            "stdout": "ok\n", "stderr": "", "stdout_truncated": False,
            "stderr_truncated": False,
        }) as run, patch("server._live_runtime_revision", return_value=SERVER_REV), \
                patch("server._capture_deploy_identity", return_value=()), \
                patch("server._revalidate_deploy_identity"), \
                patch("server._core", return_value=registry), \
                patch("sandbox.core.resolve_registered_instance", return_value={
                    "root": "/srv/sandbox/deploy-src/project",
                    "label": "default", "instance": "project-default",
                }):
            return server._remote_wp_contract(payload), run

    def test_older_pinned_controller_matching_revision_succeeds(self):
        result, run = self._call(_base())
        self.assertTrue(result["ok"])
        self.assertEqual(result["runtime_revision"], SERVER_REV)
        self.assertEqual(result["revision_check"], "exact")
        run.assert_called_once()

    def test_older_pinned_controller_mismatched_revision_refuses(self):
        result, run = self._call(_base(expected_runtime_revision=OTHER_REV))
        self.assertEqual(result["error"]["code"], "runtime_revision_mismatch")
        run.assert_not_called()

    def test_compatible_protocol_tolerates_revision_skew(self):
        result, run = self._call(_base(expected_runtime_revision=OTHER_REV,
                                       control_protocol=SERVED))
        self.assertTrue(result["ok"])
        self.assertEqual(result["runtime_revision"], SERVER_REV)
        self.assertEqual(result["revision_check"], "protocol")
        run.assert_called_once()

    def test_strict_refuses_skew_even_with_compatible_protocol(self):
        result, run = self._call(_base(expected_runtime_revision=OTHER_REV,
                                       control_protocol=SERVED, strict_runtime=True))
        self.assertEqual(result["error"]["code"], "runtime_revision_mismatch")
        run.assert_not_called()

    def test_strict_with_exact_revision_succeeds(self):
        result, _run = self._call(_base(strict_runtime=True))
        self.assertTrue(result["ok"])

    def test_incompatible_or_malformed_protocol_refuses(self):
        newer = f"{CONTROL_PROTOCOL_SPOKEN + 1}:{CONTROL_PROTOCOL_OLDEST_SERVED}"
        for value in (newer, "0:0", "garbage", 28, ""):
            with self.subTest(value=value):
                result, run = self._call(_base(expected_runtime_revision=OTHER_REV,
                                               control_protocol=value))
                self.assertEqual(result["error"]["code"], "runtime_protocol_incompatible")
                run.assert_not_called()

    def test_controller_older_than_oldest_served_refuses(self):
        with patch("sandbox.remote_runtime.protocol.CONTROL_PROTOCOL_OLDEST_SERVED", 5):
            result, run = self._call(_base(expected_runtime_revision=OTHER_REV,
                                           control_protocol="3:1"))
        self.assertEqual(result["error"]["code"], "runtime_protocol_incompatible")
        run.assert_not_called()

    def test_receipt_live_skew_refuses_even_with_compatible_protocol(self):
        with patch.dict(os.environ, {"SANDBOX_REMOTE_MCP_RUNTIME_REVISION": "c" * 24}):
            result, run = self._call(_base(control_protocol=SERVED))
        self.assertEqual(result["error"]["code"], "runtime_revision_mismatch")
        run.assert_not_called()

    def test_non_boolean_strict_runtime_is_invalid(self):
        with self.assertRaisesRegex(ValueError, "strict_runtime"):
            server._remote_wp_contract(_base(strict_runtime="yes"))


def _ok(revision, check="exact"):
    return {
        "ok": True, "wp_cli_schema": 1, "transport": "control", "status": "complete",
        "ownership": "proven", "runtime_revision": revision, "revision_check": check,
        "instance": "project-default", "stdout": "", "stderr": "", "exit_code": 0,
    }


@patch("sandbox.core._remote._remote_mcp_runtime_revision", return_value=OTHER_REV)
@patch("sandbox.core._remote._remote_control_request")
class TestControllerRevisionRequest(unittest.TestCase):
    remote = {"mcp_service": {"ownership_marker": MARKER}}

    def _run(self, **kwargs):
        return _remote.remote_wp_cli(self.remote, project_slug="project", label="default",
                                     argv=["core", "version"], timeout=5, **kwargs)

    @patch.dict(os.environ, {"SANDBOX_STRICT_RUNTIME": ""}, clear=False)
    def test_declares_protocol_and_accepts_protocol_attested_skew(self, request, _rev):
        request.return_value = _ok(SERVER_REV, "protocol")
        self._run()
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["control_protocol"], SERVED)
        self.assertEqual(payload["expected_runtime_revision"], OTHER_REV)
        self.assertNotIn("strict_runtime", payload)

    @patch.dict(os.environ, {"SANDBOX_STRICT_RUNTIME": ""}, clear=False)
    def test_unattested_skew_from_older_server_is_unknown(self, request, _rev):
        response = _ok(SERVER_REV)
        response.pop("revision_check")
        request.return_value = response
        with self.assertRaises(_remote.RemoteWpCompletionUnknown):
            self._run()

    def test_strict_omits_protocol_and_demands_exact_attestation(self, request, _rev):
        request.return_value = _ok(SERVER_REV, "protocol")
        with self.assertRaises(_remote.RemoteWpCompletionUnknown):
            self._run(strict_runtime=True)
        payload = request.call_args.kwargs["payload"]
        self.assertIs(payload["strict_runtime"], True)
        self.assertNotIn("control_protocol", payload)

    @patch.dict(os.environ, {"SANDBOX_STRICT_RUNTIME": "1"}, clear=False)
    def test_strict_environment_is_honoured(self, request, _rev):
        request.return_value = _ok(OTHER_REV)
        self._run()
        self.assertIs(request.call_args.kwargs["payload"]["strict_runtime"], True)

    def test_older_server_revision_refusal_stays_a_refusal(self, request, _rev):
        request.return_value = {"ok": False, "wp_cli_schema": 1, "transport": "control",
                                "error": {"code": "runtime_revision_mismatch"}}
        with self.assertRaises(_remote.RemoteWpRefusalError) as raised:
            self._run()
        self.assertEqual(raised.exception.code, "runtime_revision_mismatch")

    def test_incompatible_protocol_refusal_is_named(self, request, _rev):
        request.return_value = {"ok": False, "wp_cli_schema": 1, "transport": "control",
                                "error": {"code": "runtime_protocol_incompatible"}}
        with self.assertRaises(_remote.RemoteWpRefusalError) as raised:
            self._run()
        self.assertEqual(raised.exception.code, "runtime_protocol_incompatible")


class TestPlanToApplyRevisionChecksUntouched(unittest.TestCase):
    def test_exact_revision_binders_have_no_working_tree_changes(self):
        paths = ["sandbox/resources/host_memory/remote.py",
                 "sandbox/resources/cleanup_routine/host.py"]
        result = subprocess.run(["git", "status", "--porcelain", "--", *paths],
                                cwd=ROOT, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            self.skipTest("git is unavailable")
        self.assertEqual(result.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
