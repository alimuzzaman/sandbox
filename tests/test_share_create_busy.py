"""Share create on a target that recovery or another operation holds says so.

The fence stays (a stack mid-recovery is about to change its containers, and
its links with them), but the refusal is ``host_target_busy`` with "try again
after it finishes", never ``owner_share_target_changed`` or ``share_failed``.
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import sandbox.commands.hosting as hosting_cmd
from sandbox.commands import host_share, ui_dash
from sandbox.hosting import owner_panel_share, server_share
from sandbox.hosting.share import ShareRefusal


class ControllerFenceTests(unittest.TestCase):
    def test_every_fence_carries_the_busy_code(self):
        for record in ({"active_operation": {"id": "op"}},
                       {"recovery_uncertainty": {"at": 1}},
                       {"image_activation": {"active": {"id": "img"}}}):
            with self.subTest(record=sorted(record)):
                with self.assertRaises(hosting_cmd.hosting.HostingError) as raised:
                    hosting_cmd._assert_no_active_host_operation({"hosts": {"k": record}}, "k")
                self.assertEqual(host_share._refusal_from(raised.exception).code, "host_target_busy")

    def test_a_free_target_passes(self):
        hosting_cmd._assert_no_active_host_operation({"hosts": {"k": {}}}, "k")

    def test_a_held_writer_lock_is_busy(self):
        found = SimpleNamespace(validated={}, remote="vps")
        with patch.object(hosting_cmd, "_with_host_writer_lock", side_effect=TimeoutError):
            with self.assertRaises(ShareRefusal) as raised:
                host_share._mint_locked(found, None, None)
            self.assertEqual(raised.exception.code, "host_target_busy")
            with self.assertRaises(ShareRefusal) as raised:
                server_share._locked(found, lambda: None)
            self.assertEqual(raised.exception.code, "host_target_busy")

    def test_a_held_fanout_target_lock_is_busy(self):
        class Port:
            @contextmanager
            def target_mutation_transaction(self, _key):
                raise TimeoutError("operation_busy")
                yield  # pragma: no cover

        repository = SimpleNamespace(target_mutation_port=lambda _capability: Port())
        from sandbox.hosting.share.attempts import Target
        target = Target("vps", "p", "e")
        with patch.object(hosting_cmd, "RecoveryRepository", return_value=repository):
            with self.assertRaises(hosting_cmd.hosting.HostingError) as raised:
                with hosting_cmd._host_share_effects([target]):
                    pass
        self.assertEqual(host_share._refusal_from(raised.exception).code, "host_target_busy")


class OwnerPanelLeaseTests(unittest.TestCase):
    def _held(self, error):
        home = tempfile.mkdtemp()
        grant = SimpleNamespace(owner=SimpleNamespace(sandbox_home=home),
                                snapshot={"project": "p", "environment": "e", "native_keys": []})

        @contextmanager
        def lease(*_args, **_kwargs):
            raise error
            yield  # pragma: no cover

        with patch.object(owner_panel_share, "apply_lease", lease):
            with owner_panel_share._held([grant], {"id": "a-1"}):
                pass

    def test_a_held_apply_lease_is_busy(self):
        for error in (ValueError("another operation holds the target apply lease"),
                      BlockingIOError()):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(ShareRefusal) as raised:
                    self._held(error)
                self.assertEqual(raised.exception.code, "host_target_busy")

    def test_other_lease_errors_are_not_reported_as_busy(self):
        with self.assertRaises(ValueError):
            self._held(ValueError("owner target lease is linked"))


class PanelMessageTests(unittest.TestCase):
    def test_the_panel_names_the_busy_code_and_says_to_retry(self):
        failure = ui_dash._share_failure({"code": "host_target_busy"})
        self.assertEqual(failure["code"], "host_target_busy")
        self.assertIn("try again after it finishes", failure["message"])


if __name__ == "__main__":
    unittest.main()
