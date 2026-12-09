"""Feedback 9cf6dfa8: an old release's sb ran without any sign it was not current."""
import io
import os
import tempfile
import unittest
from pathlib import Path

from sandbox.remote_runtime.stale_release import stale_release, warn_if_stale_release


class StaleReleaseTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.home)
        for name in ("aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb"):
            (self.home / "releases" / name).mkdir(parents=True)
        os.symlink("releases/bbbbbbbbbbbbbbbbbbbbbbbb", self.home / "current")
        os.symlink("current", self.home / "sb-src")

    def test_an_older_release_is_named_with_the_current_one(self):
        stream = io.StringIO()
        warn_if_stale_release(self.home / "releases" / "aaaaaaaaaaaaaaaaaaaaaaaa", stream, environ={})
        self.assertIn("release aaaaaaaaaaaaaaaaaaaaaaaa, not the current release bbbbbbbbbbbbbbbbbbbbbbbb",
                      stream.getvalue())

    def test_current_and_its_aliases_are_quiet(self):
        for root in (self.home / "current", self.home / "sb-src",
                     self.home / "releases" / "bbbbbbbbbbbbbbbbbbbbbbbb"):
            with self.subTest(root=root.name):
                self.assertIsNone(stale_release(root, {}))

    def test_a_durable_job_keeps_its_admitted_release_quietly(self):
        self.assertIsNone(stale_release(self.home / "releases" / "aaaaaaaaaaaaaaaaaaaaaaaa",
                                        {"SANDBOX_DURABLE_JOB_ID": "j"}))

    def test_a_checkout_outside_the_release_layout_is_quiet(self):
        self.assertIsNone(stale_release(Path(__file__).resolve().parents[1], {}))
        os.unlink(self.home / "current")
        self.assertIsNone(stale_release(self.home / "releases" / "aaaaaaaaaaaaaaaaaaaaaaaa", {}))


if __name__ == "__main__":
    unittest.main()
