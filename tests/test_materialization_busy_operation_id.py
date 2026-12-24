"""A busy remote source lock names its holder (sb feedback 1838aa2d).

The real coordinator program runs locally against a temp directory: a second
acquire exits 73 and prints the holder's operation id, and the lease surfaces
it on ``RemoteMaterializationBusy.operation_id``. Anything unreadable degrades
to None, never to a parse error or to text copied from the lock file.
"""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.core import _remote
from sandbox.core.remote_materialization import (
    COORDINATOR, RemoteMaterializationBusy, RemoteMaterializationLease)
from sandbox.workspaces.checkout import materialization_lock_name

HOLDER = "0123456789abcdef0123456789abcdef"


def local_transport(remote, command, *, timeout, input_data=None):
    """Run the coordinator command here, under this interpreter."""
    argv = shlex.split(command)
    if argv[0] == "python3":
        argv[0] = sys.executable
    return subprocess.run(argv, input=input_data, capture_output=True, timeout=timeout)


def fixed_transport(stdout, returncode=73):
    def transport(remote, command, *, timeout, input_data=None):
        return subprocess.CompletedProcess(command, returncode, stdout, b"")
    return transport


class CoordinatorBusyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.parent = Path(self._tmp.name).resolve()
        self.target = str(self.parent / "src")
        self.lock = self.parent / materialization_lock_name(self.target)

    def _coordinator(self, action, token):
        return subprocess.run(
            [sys.executable, "-c", COORDINATOR, action, str(self.parent), self.lock.name, token],
            capture_output=True, timeout=30)

    def _lease(self, **kwargs):
        return RemoteMaterializationLease({"name": "box"}, self.target, local_transport, **kwargs)

    def test_held_lock_exits_73_and_names_the_holder(self):
        holder = self._lease().acquire()
        result = self._coordinator("acquire", "f" * 32)
        self.assertEqual(result.returncode, 73)
        self.assertLessEqual(len(result.stdout), 4096)
        self.assertEqual(json.loads(result.stdout),
                         {"schema_version": 1, "state": "busy",
                          "holder_operation_id": holder.operation_id})
        holder.release()

    def test_lease_acquire_raises_busy_with_the_holder_id(self):
        holder = self._lease().acquire()
        with self.assertRaises(RemoteMaterializationBusy) as caught:
            self._lease().acquire()
        self.assertEqual(caught.exception.operation_id, holder.operation_id)
        self.assertEqual(str(caught.exception), "remote source materialization lock is busy")
        # The refused lease never touched the holder: it still releases.
        holder.release()
        self._lease().acquire().release()

    def _plant(self, control):
        os.mkdir(self.lock, 0o700)
        if control is not None:
            path = self.lock / "control"
            path.write_bytes(control)
            os.chmod(path, 0o600)

    def _assert_unknown_holder(self):
        result = self._coordinator("acquire", "f" * 32)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(json.loads(result.stdout)["holder_operation_id"], None)
        with self.assertRaises(RemoteMaterializationBusy) as caught:
            self._lease().acquire()
        self.assertIsNone(caught.exception.operation_id)

    def test_unreadable_or_invalid_holder_degrades_to_none(self):
        cases = {
            "no control yet": None,
            "corrupt": b"{not json",
            "not an object": b"[1, 2]",
            "path traversal": json.dumps({"operation_id": "../../etc/passwd"}).encode(),
            "uppercase hex": json.dumps({"operation_id": HOLDER.upper()}).encode(),
            "trailing newline": json.dumps({"operation_id": HOLDER + "\n"}).encode(),
            "oversized": json.dumps({"operation_id": HOLDER, "pad": "x" * 5000}).encode(),
            "invalid utf-8": b"\xff\xfe" * 10,
        }
        for label, control in cases.items():
            with self.subTest(label):
                self._plant(control)
                try:
                    self._assert_unknown_holder()
                finally:
                    if (self.lock / "control").exists():
                        os.unlink(self.lock / "control")
                    os.rmdir(self.lock)

    def test_symlinked_control_is_not_followed(self):
        secret = self.parent / "elsewhere"
        secret.write_text(json.dumps({"operation_id": HOLDER}))
        os.mkdir(self.lock, 0o700)
        os.symlink(secret, self.lock / "control")
        self._assert_unknown_holder()


@unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc/locks")
class LiveHolderTests(unittest.TestCase):
    _lease, _plant = CoordinatorBusyTests._lease, CoordinatorBusyTests._plant
    REMOTE = {"ssh": "owner@host", "_remote_name": "box"}

    def setUp(self):
        CoordinatorBusyTests.setUp(self)
        self.calls = 0

        def shell(_remote, command, *, timeout, input_data=None):
            self.calls += 1
            return subprocess.run(["/bin/sh", "-c", command], input=input_data,
                                  capture_output=True, timeout=timeout)
        self.enterContext(patch.object(_remote, "ssh_run", shell))
        runtime = tempfile.TemporaryDirectory()
        self.addCleanup(runtime.cleanup)
        self.enterContext(patch.object(_remote, "RUNTIME_DIR", Path(runtime.name)))

    def _refusal(self):
        with self.assertRaises(RemoteMaterializationBusy) as caught:
            with _remote._remote_materialization_lock(self.REMOTE, self.target):
                self.fail("took a held lock")
        text = str(caught.exception)
        self.assertTrue(text.startswith("remote source materialization lock is busy"))
        self.assertIn("inspect with `sb remote materialization inspect box", text)
        self.assertEqual("Another start of this project is copying its source right now; "
                         "start this one again in about 15 seconds." in text, caught.exception.live)
        return caught.exception.live

    def _age(self, seconds):
        for path in (self.lock / "control", self.lock):
            if path.exists():
                then = path.stat().st_mtime - seconds
                os.utime(path, (then, then))

    def test_a_holder_that_wrote_just_now_is_live(self):
        holder = self._lease().acquire()
        self.assertTrue(self._refusal())
        self.assertEqual(self.calls, 2)  # the acquire and one look
        holder.release()

    def test_a_long_step_is_live_and_the_look_does_not_disturb_it(self):
        self._lease().acquire()
        self._age(600)
        with open(self.lock / "control") as control:
            fcntl.flock(control, fcntl.LOCK_EX)
            self.assertTrue(self._refusal())

    def test_a_lock_released_since_the_refusal_is_retryable_too(self):
        holder = self._lease().acquire()
        shell = _remote.ssh_run

        def released_after_the_refusal(remote, command, **kwargs):
            result = shell(remote, command, **kwargs)
            if result.returncode == 73:
                holder.release()
            return result
        with patch.object(_remote, "ssh_run", released_after_the_refusal):
            self.assertTrue(self._refusal())

    def test_an_old_lock_without_a_running_step_is_not_called_live(self):
        self._lease().acquire()
        self._age(600)
        self.assertFalse(self._refusal())

    def test_a_lock_without_a_control_file_is_live_while_it_is_new(self):
        self._plant(None)
        self.assertTrue(self._refusal())
        self._age(600)
        self.assertFalse(self._refusal())

    def test_a_dangling_link_in_the_locks_place_is_not_a_released_lock(self):
        self.lock.symlink_to("missing")
        self.assertFalse(self._refusal())

    def test_another_kind_of_lock_on_the_control_file_is_no_running_step(self):
        self._lease().acquire()
        self._age(600)
        with open(self.lock / "control", "r+") as control:
            fcntl.lockf(control, fcntl.LOCK_EX)
            self.assertFalse(self._refusal())

    def test_a_look_that_fails_keeps_the_original_refusal(self):
        self._lease().acquire()
        shell = _remote.ssh_run
        for error in (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), OSError("no ssh"),
                      subprocess.TimeoutExpired("ssh", 15)):
            def fails_after_the_refusal(remote, command, **kwargs):
                if "/proc/locks" in command:
                    raise error
                return shell(remote, command, **kwargs)
            with self.subTest(type(error).__name__), patch.object(_remote, "ssh_run", fails_after_the_refusal):
                self.assertFalse(self._refusal())

    def test_an_operation_this_controller_lost_is_never_called_live(self):
        holder = self._lease().acquire()
        _remote._record_materialization(self.REMOTE, self.target, holder.operation_id)
        with patch.object(_remote, "_reconcile_recorded_materialization", return_value=None):
            self.assertFalse(self._refusal())


class LeaseBusyParsingTests(unittest.TestCase):
    def _busy(self, stdout):
        lease = RemoteMaterializationLease({"name": "box"}, "/srv/src", fixed_transport(stdout))
        with self.assertRaises(RemoteMaterializationBusy) as caught:
            lease.acquire()
        self.assertFalse(lease.unknown)
        return caught.exception.operation_id

    def test_valid_bytes_and_text_stdout(self):
        line = json.dumps({"schema_version": 1, "state": "busy", "holder_operation_id": HOLDER})
        self.assertEqual(self._busy(line.encode()), HOLDER)
        self.assertEqual(self._busy(line + "\n"), HOLDER)

    def test_bad_stdout_degrades_to_none(self):
        valid = {"schema_version": 1, "state": "busy", "holder_operation_id": HOLDER}
        cases = {
            "missing": None,
            "empty": b"",
            "not json": b"busy",
            "list": b"[]",
            "null holder": json.dumps(dict(valid, holder_operation_id=None)).encode(),
            "wrong schema": json.dumps(dict(valid, schema_version=2)).encode(),
            "wrong state": json.dumps(dict(valid, state="idle")).encode(),
            "path traversal": json.dumps(dict(valid, holder_operation_id="../" + HOLDER)).encode(),
            "non-hex": json.dumps(dict(valid, holder_operation_id="z" * 32)).encode(),
            "not a string": json.dumps(dict(valid, holder_operation_id=12345)).encode(),
            "oversized": json.dumps(dict(valid, pad="x" * 5000)).encode(),
            "non-ascii text": "é" * 10,
            "invalid utf-8": b"\xff" * 10,
            "deep nesting": b"[" * 100000,
        }
        for label, stdout in cases.items():
            with self.subTest(label):
                self.assertIsNone(self._busy(stdout))

    def test_exception_validates_its_operation_id(self):
        self.assertIsNone(RemoteMaterializationBusy("busy").operation_id)
        self.assertIsNone(RemoteMaterializationBusy().operation_id)
        self.assertEqual(str(RemoteMaterializationBusy()), "remote source materialization lock is busy")
        self.assertEqual(RemoteMaterializationBusy("busy", operation_id=HOLDER).operation_id, HOLDER)
        for bad in ("OPERATION_ID", HOLDER.upper(), HOLDER + "0", "../x", 7):
            self.assertIsNone(RemoteMaterializationBusy("busy", operation_id=bad).operation_id)


class CliBusyDetailTests(unittest.TestCase):
    def _payload(self, error, retryable=False):
        import sandbox.cli as cli
        args = SimpleNamespace(json=True, remote="vps", cmd="job-start")
        mapped = cli._transient_remote_error(error, args)
        self.assertEqual((mapped.code, mapped.retryable), ("remote_materialization_busy", retryable))
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                cli._dispatch_remote_transport_error(mapped, args)
        return mapped, json.loads(output.getvalue())

    def test_holder_id_is_carried_as_detail(self):
        mapped, payload = self._payload(RemoteMaterializationBusy("busy", operation_id=HOLDER))
        self.assertEqual(mapped.detail, {"operation_id": HOLDER})
        self.assertEqual(payload["detail"], {"operation_id": HOLDER})
        self.assertFalse(payload["retryable"])

    def test_a_live_holder_makes_the_refusal_retryable_and_keeps_its_whole_text(self):
        busy = RemoteMaterializationBusy("busy", operation_id=HOLDER)
        with patch.object(_remote, "ssh_run", lambda *_a, **_k: subprocess.CompletedProcess(
                "", 0, b"", b"")), patch.object(RemoteMaterializationLease, "acquire", side_effect=busy), \
                patch.object(_remote, "recorded_materialization_operations", return_value={}), \
                self.assertRaises(RemoteMaterializationBusy) as caught:
            with _remote._remote_materialization_lock(LiveHolderTests.REMOTE, "/srv/src"):
                pass
        _mapped, payload = self._payload(caught.exception, retryable=True)
        self.assertTrue(payload["retryable"])
        self.assertIn(HOLDER, payload["error"])
        self.assertTrue(payload["error"].endswith("start this one again in about 15 seconds."))

    def test_unknown_holder_omits_detail(self):
        mapped, payload = self._payload(RemoteMaterializationBusy("busy"))
        self.assertIsNone(mapped.detail)
        self.assertNotIn("detail", payload)


class CoordinatorDiskFullTests(unittest.TestCase):
    """sb feedback 115c9340: a full server disk is named, not called a lock problem."""

    def _full_disk(self, call):
        """The real coordinator, with one system call failing as on a full disk."""
        fail = ("import errno, os\n"
                f"_real = os.{call}\n"
                "def _full(*args, **kwargs):\n"
                "    if CONDITION:\n"
                "        raise OSError(errno.ENOSPC, 'No space left on device')\n"
                "    return _real(*args, **kwargs)\n"
                f"os.{call} = _full\n")
        fail = fail.replace("CONDITION", "args[0] == 'control'" if call == "open" else "True")

        def transport(remote, command, *, timeout, input_data=None):
            argv = shlex.split(command)
            argv[0], argv[2] = sys.executable, fail + argv[2]
            return subprocess.run(argv, input=input_data, capture_output=True, timeout=timeout)
        return transport

    def test_acquire_names_the_full_disk_and_leaves_no_lock(self):
        from sandbox.core.remote_materialization import RemoteMaterializationDiskFull
        for call in ("mkdir", "open", "write"):
            with self.subTest(call=call), tempfile.TemporaryDirectory() as directory:
                parent = Path(directory).resolve()
                lease = RemoteMaterializationLease(
                    {"name": "box"}, str(parent / "src"), self._full_disk(call))
                with self.assertRaisesRegex(RemoteMaterializationDiskFull, "disk .* is full"):
                    lease.acquire()
                self.assertFalse(lease.unknown)
                self.assertEqual(list(parent.iterdir()), [])

    def test_the_command_line_reports_its_own_code(self):
        from sandbox.cli import _transient_remote_error
        from sandbox.core.remote_materialization import RemoteMaterializationDiskFull
        error = _transient_remote_error(RemoteMaterializationDiskFull("/srv"),
                                        SimpleNamespace(cmd="ensure", remote="box"))
        self.assertEqual((error.code, error.retryable), ("remote_disk_full", False))

    def test_a_failed_reset_mentions_the_full_disk_only_when_it_is_full(self):
        for free, expected in ((0, True), (50_000_000, False)):
            answer = subprocess.CompletedProcess(
                [], 0, f"Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/a 9 9 {free} 100% /\n", "")
            with self.subTest(free=free), patch.object(_remote, "ssh_run", return_value=answer):
                self.assertEqual("is full" in _remote._full_disk_note({}, "/srv/src"), expected)


if __name__ == "__main__":
    unittest.main()
