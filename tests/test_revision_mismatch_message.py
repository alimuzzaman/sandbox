"""Revision mismatch errors name both revisions so a matching checkout is findable."""

import unittest
from unittest.mock import patch

from sandbox.resources.context import _require_compatible_runtime
from sandbox.resources.host_memory.remote import RemoteProtocolError
from sandbox.resources.runtime_mismatch import mismatch_message

_RECORD = {"mcp_service": {"runtime_revision": "a" * 24}}


def _status(state, *, installed=40, local=41, source="c" * 40):
    return {"installed_runtime_revision": "a" * 24, "local_runtime_revision": "b" * 24,
            "installed_source_revision": source,
            "control_protocol": {"installed": {"spoken": installed}, "local": {"spoken": local}},
            "compatibility": {"state": state, "ok": False}}


class RevisionMismatchMessageTests(unittest.TestCase):
    def test_an_older_remote_names_both_sides_and_one_command(self):
        message = mismatch_message(_status("protocol_newer"), "vps")
        self.assertIn("the remote runtime is older than this controller", message)
        self.assertIn("The remote runs runtime aaaaaaaaaaaa, control protocol 40, "
                      "source commit cccccccccccc;", message)
        self.assertIn("this controller is runtime bbbbbbbbbbbb, control protocol 41.", message)
        self.assertNotIn("a" * 13, message)
        self.assertIn("a Sandbox checkout at " + "c" * 40, message)
        self.assertEqual(message.count("./sb "), 1)
        # Some envelopes keep only 240 characters.
        self.assertIn("`./sb remote service migrate vps --plan`", message[:240])
        self.assertNotIn("remote up", message)

    def test_an_older_controller_is_never_told_to_migrate(self):
        message = mismatch_message(_status("protocol_too_old", installed=50), "vps")
        self.assertIn("this controller is older", message)
        self.assertNotIn("migrate", message)

    def test_an_unreadable_state_says_so_and_points_at_the_status(self):
        message = mismatch_message(None, "vps", installed="a" * 24, controller="b" * 24)
        self.assertIn("could not be read", message)
        self.assertIn("./sb remote service status vps", message)
        self.assertIn("a" * 12, message)
        self.assertNotIn("older", message)

    def test_strict_mode_is_named(self):
        status = _status("compatible", installed=41)
        status["compatibility"]["strict"] = True
        message = mismatch_message(status, "vps")
        self.assertIn("strict runtime mode needs the exact revision", message)
        self.assertIn("migrate vps --plan", message)

    def test_values_that_are_not_hex_or_a_registered_name_are_not_echoed(self):
        status = _status("protocol_newer", source="token=secret")
        status["installed_runtime_revision"] = "token=secret"
        message = mismatch_message(status, "x; token=secret")
        self.assertNotIn("secret", message)
        self.assertIn("unknown", message)
        self.assertIn("<remote>", message)


class RequireCompatibleRuntimeTests(unittest.TestCase):
    def _run(self, local, status):
        probe = patch("sandbox.core._remote.remote_runtime_status_for_operation",
                      side_effect=status if isinstance(status, Exception) else None,
                      return_value=None if isinstance(status, Exception) else status)
        with patch("sandbox.core._remote._remote_mcp_runtime_revision", return_value=local), \
                probe as probed:
            _require_compatible_runtime("vps", _RECORD)
        return probed

    def test_same_revision_skips_the_live_probe(self):
        self.assertFalse(self._run("a" * 24, {}).called)

    def test_compatible_different_revision_is_admitted(self):
        probed = self._run("b" * 24, {"runtime_revision_state": "mismatch",
                                      "compatibility": {"state": "compatible", "ok": True}})
        self.assertTrue(probed.called)

    def test_incompatible_or_unreachable_runtime_is_refused(self):
        for status in ({"runtime_revision_state": "mismatch",
                        "compatibility": {"state": "protocol_newer", "ok": False}},
                       RuntimeError("ssh token=secret")):
            with self.subTest(status=status), self.assertRaises(RemoteProtocolError) as caught:
                self._run("b" * 24, status)
            self.assertEqual(caught.exception.code, "remote_runtime_revision_mismatch")
            self.assertNotIn("secret", str(caught.exception))

    def test_the_verb_admits_an_older_runtime_only_when_named(self):
        """Decision 0030."""
        from sandbox.remote_runtime.protocol import local_protocol
        from sandbox.remote_runtime.verdict import required_protocol
        spoken = required_protocol("server.cli")
        if spoken == local_protocol().spoken:
            self.skipTest("the server CLI payloads changed at the current protocol")
        from sandbox.core._remote import _runtime_compatibility_fields
        status = {"installed_runtime_revision": "a" * 24,
                  **_runtime_compatibility_fields("b" * 24, "a" * 24, f"{spoken}:1", determinate=True)}
        with patch("sandbox.core._remote._remote_mcp_runtime_revision", return_value="b" * 24), \
                patch("sandbox.core._remote.remote_runtime_status_for_operation", return_value=status):
            _require_compatible_runtime("vps", _RECORD, verb="server.cli")
            with self.assertRaises(RemoteProtocolError):
                _require_compatible_runtime("vps", _RECORD)


if __name__ == "__main__":
    unittest.main()
