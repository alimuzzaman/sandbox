"""Nonsecret writer subprocess checks, not retained-owner acceptance."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from sandbox.hosting.runtime_file_writer import PROGRAM
from tests.subprocess_support import run_test_process


class RuntimeFileWriterTest(unittest.TestCase):
    def invoke(self, path, payload=b"public fixture\n", *, program=PROGRAM):
        frame = len(payload).to_bytes(8, "big") + payload
        return run_test_process([sys.executable, "-c", program, str(path), "0600"],
            input=frame, capture_output=True, timeout=10,
            env={"HOME": str(path.parent), "SANDBOX_AUTO_UPDATE": "0"})

    def test_publish_and_idempotent_receipts(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary).resolve() / "new-parent" / "sample"
            first = self.invoke(path)
            self.assertEqual(first.returncode, 0)
            self.assertEqual(json.loads(first.stdout), {"ok": True, "status": "published"})
            identity = path.stat().st_ino
            second = self.invoke(path)
            self.assertEqual(second.returncode, 0)
            self.assertEqual(json.loads(second.stdout), {"ok": True, "status": "already_current"})
            self.assertEqual(path.read_bytes(), b"public fixture\n")
            self.assertEqual(path.stat().st_ino, identity)

    @unittest.skipUnless(hasattr(os, "O_PATH") and os.geteuid() != 0,
                         "requires non-root Linux search-only directory semantics")
    def test_search_only_ancestor_does_not_require_listing_permission(self):
        with tempfile.TemporaryDirectory() as temporary:
            ancestor = Path(temporary).resolve() / "search-only"
            parent = ancestor / "private"
            parent.mkdir(parents=True, mode=0o700)
            ancestor.chmod(0o111)
            try:
                with self.assertRaises(PermissionError):
                    os.open(ancestor, os.O_RDONLY | os.O_DIRECTORY)
                result = self.invoke(parent / "sample")
                self.assertEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout), {"ok": True, "status": "published"})
            finally:
                ancestor.chmod(0o700)

    def test_symlink_ancestor_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            actual = root / "actual"
            actual.mkdir(mode=0o700)
            link = root / "alias"
            link.symlink_to(actual, target_is_directory=True)
            result = self.invoke(link / "sample")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout), {"ok": False, "status": "not_published"})
            self.assertFalse((actual / "sample").exists())

    def test_group_writable_ancestor_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary).resolve() / "unsafe"
            parent.mkdir()
            parent.chmod(0o770)
            result = self.invoke(parent / "sample")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout), {"ok": False, "status": "not_published"})
            self.assertFalse((parent / "sample").exists())

    def test_failed_sync_reports_publication_boundary_without_partial_bytes(self):
        for fail_directory_sync in (False, True):
            with self.subTest(fail_directory_sync=fail_directory_sync), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary).resolve() / "sample"
                path.write_bytes(b"before\n")
                path.chmod(0o600)
                inject = f"""
import os, stat
real_fsync = os.fsync
def interrupted_fsync(fd):
    if stat.S_ISDIR(os.fstat(fd).st_mode) == {fail_directory_sync!r}:
        raise InterruptedError("synthetic sync interruption")
    return real_fsync(fd)
os.fsync = interrupted_fsync
"""
                result = self.invoke(path, b"after\n", program=inject + PROGRAM)
                expected = "publication_unknown" if fail_directory_sync else "not_published"
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout), {"ok": False, "status": expected})
                self.assertEqual(path.read_bytes(), b"after\n" if fail_directory_sync else b"before\n")
                self.assertEqual(list(path.parent.glob(".sample.sandbox-stage-*")), [])


if __name__ == "__main__":
    unittest.main()
