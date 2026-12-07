"""A busy remote source lock names its holder (sb feedback 1838aa2d).

The real coordinator program runs locally against a temp directory: a second
acquire exits 73 and prints the holder's operation id, and the lease surfaces
it on ``RemoteMaterializationBusy.operation_id``. Anything unreadable degrades
to None, never to a parse error or to text copied from the lock file.
"""
from __future__ import annotations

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
    def _payload(self, error):
        import sandbox.cli as cli
        args = SimpleNamespace(json=True, remote="vps", cmd="job-start")
        mapped = cli._transient_remote_error(error, args)
        self.assertEqual((mapped.code, mapped.retryable), ("remote_materialization_busy", False))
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

    def test_unknown_holder_omits_detail(self):
        mapped, payload = self._payload(RemoteMaterializationBusy("busy"))
        self.assertIsNone(mapped.detail)
        self.assertNotIn("detail", payload)


if __name__ == "__main__":
    unittest.main()
