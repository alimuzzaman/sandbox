"""`sb host busy --here`: a read-only snapshot of Sandbox work on this host."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from sandbox.commands import host_busy
from sandbox.resources import host_guard


class HostActivityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "sandbox"
        self.runtime = self.home / "runtime"
        self.runtime.mkdir(parents=True)
        self.locks = Path(directory.name) / "locks"
        self.locks.mkdir()
        apply = tuple(str(self.locks / Path(path).name) for path in host_guard.APPLY_TRANSACTION_LOCKS)
        publish = str(self.locks / Path(host_guard.COMPOSE_PUBLISH_LOCK).name)
        for patcher in (mock.patch.object(host_guard, "APPLY_TRANSACTION_LOCKS", apply),
                        mock.patch.object(host_guard, "COMPOSE_PUBLISH_LOCK", publish)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.apply, self.publish = apply, publish
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def hold(self, path):
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self.stack.callback(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)

    def activity(self):
        return host_guard.host_activity(self.runtime)

    def test_idle_host_creates_nothing(self):
        self.assertEqual(self.activity(), {"busy": False, "apply_in_progress": False,
                                           "recreate_in_progress": False, "reclaim_in_progress": False,
                                           "target_leases": []})
        self.assertEqual(list(self.locks.iterdir()), [])
        self.assertFalse(host_guard.reclaim_guard_path(self.runtime).exists())

    def test_each_apply_transaction_lock_reports_an_apply(self):
        for path in self.apply:
            with self.subTest(path=path), ExitStack() as stack:
                descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                stack.callback(os.close, descriptor)
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                state = self.activity()
                self.assertTrue(state["busy"] and state["apply_in_progress"])
        self.assertFalse(self.activity()["busy"])  # released locks read as idle

    def test_target_lease_reports_an_apply(self):
        (self.home / ".sandbox").mkdir()
        (self.home / ".sandbox" / "host-apply-demo-app-pr-123.lease").write_text("tok owner 1700000000\n")
        (self.home / ".sandbox" / "host-apply-demo-app-pr-123.lease.lock").write_text("")
        (self.home / ".sandbox" / "host-source-demo-app.lock").write_text("")
        state = self.activity()
        self.assertTrue(state["apply_in_progress"])
        self.assertEqual(state["target_leases"], [{"target": "demo-app-pr-123", "since": 1700000000}])

    def test_symlinked_lease_is_ignored(self):
        (self.home / ".sandbox").mkdir()
        (self.home / "elsewhere").write_text("tok owner 1\n")
        (self.home / ".sandbox" / "host-apply-x-y.lease").symlink_to(self.home / "elsewhere")
        self.assertFalse(self.activity()["busy"])

    def test_compose_publish_lock_reports_a_recreate(self):
        self.hold(self.publish)
        state = self.activity()
        self.assertEqual((state["busy"], state["recreate_in_progress"], state["apply_in_progress"]),
                         (True, True, False))

    def test_exclusive_reclaim_reports_a_reclaim_and_shared_publishers_do_not(self):
        with host_guard.try_reclaim_guard(runtime=self.runtime, shared=True) as acquired:
            self.assertTrue(acquired)
            self.assertFalse(self.activity()["reclaim_in_progress"])
        with host_guard.try_reclaim_guard(runtime=self.runtime) as acquired:
            self.assertTrue(acquired)
            state = self.activity()
            self.assertTrue(state["busy"] and state["reclaim_in_progress"])


class CommandTests(unittest.TestCase):
    def run_command(self, **fields):
        args = SimpleNamespace(here=True, json=True, **fields)
        out = io.StringIO()
        with mock.patch.object(host_guard, "host_activity", return_value={
                "busy": True, "apply_in_progress": False, "recreate_in_progress": True,
                "reclaim_in_progress": False, "target_leases": []}), \
                mock.patch("sys.stdout", out):
            host_busy.cmd_host_busy(args)
        return out.getvalue()

    def test_json_shape(self):
        payload = json.loads(self.run_command())
        self.assertEqual(payload, {"ok": True, "action": "host-busy", "busy": True,
                                   "apply_in_progress": False, "recreate_in_progress": True,
                                   "reclaim_in_progress": False, "target_leases": []})

    def test_text_names_the_running_work(self):
        self.assertEqual(self._text(), "busy: recreate in progress\n")

    def _text(self):
        args = SimpleNamespace(here=True, json=False)
        out = io.StringIO()
        with mock.patch.object(host_guard, "host_activity", return_value={
                "busy": True, "apply_in_progress": False, "recreate_in_progress": True,
                "reclaim_in_progress": False, "target_leases": []}), mock.patch("sys.stdout", out):
            host_busy.cmd_host_busy(args)
        return out.getvalue()

    def test_refuses_without_here(self):
        with self.assertRaises(SystemExit):
            host_busy.cmd_host_busy(SimpleNamespace(here=False, json=True))


if __name__ == "__main__":
    unittest.main()
