"""The storage scan runs in its own named systemd unit, one at a time."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from sandbox.resources import index_refresh

ACTIVE = "ActiveState=active\nExecMainStartTimestamp=Sun 2026-12-13 00:30:00 UTC\n"
IDLE = "ActiveState=inactive\nExecMainStartTimestamp=\n"


class StartTest(unittest.TestCase):
    def start(self, *answers):
        """Run ``start`` with one canned (code, output) per command; return (outcome, argvs)."""
        replies, calls = list(answers), []

        def run(argv, timeout=15):
            calls.append(argv)
            return replies.pop(0)

        with patch.object(index_refresh, "_run", run), \
                patch.object(index_refresh.shutil, "which", return_value="/usr/bin/tool"):
            return index_refresh.start(), calls

    def test_start_launches_one_bounded_low_priority_unit(self):
        outcome, calls = self.start((0, IDLE), (0, ""))
        self.assertEqual(outcome, "started")
        argv = calls[1]
        self.assertEqual(argv[:2], ["systemd-run", "--user"])
        for part in ("--collect", "--unit=sandbox-storage-index", "--property=Nice=10",
                     f"--property=RuntimeMaxSec={index_refresh.SCAN_BUDGET_SECONDS + 60}"):
            self.assertIn(part, argv)
        self.assertEqual(argv[-2:], ["-m", "sandbox.resources.index_refresh"])
        root = next(part for part in argv if part.startswith("--working-directory=")).split("=", 1)[1]
        self.assertTrue((Path(root) / "sandbox" / "resources" / "index_refresh.py").is_file())

    def test_a_second_start_never_runs_a_second_scan(self):
        outcome, calls = self.start((0, ACTIVE))
        self.assertEqual((outcome, len(calls)), ("running", 1))
        # Lost the race: systemd refuses the name, and the unit is the other caller's.
        self.assertEqual(self.start((0, IDLE), (1, ""), (0, ACTIVE))[0], "running")

    def test_a_host_that_cannot_start_the_unit_says_so(self):
        self.assertEqual(self.start((1, ""), (1, ""), (1, ""))[0], "unavailable")
        with patch.object(index_refresh.shutil, "which", return_value=None), \
                patch.object(index_refresh, "_run", side_effect=AssertionError("no command")):
            self.assertEqual(index_refresh.start(), "unavailable")
            self.assertEqual(index_refresh.running(), {"running": False, "started_at": None})

    def test_running_reports_the_start_time(self):
        with patch.object(index_refresh, "_run", return_value=(0, ACTIVE)), \
                patch.object(index_refresh.shutil, "which", return_value="/usr/bin/systemctl"):
            self.assertEqual(index_refresh.running(),
                             {"running": True, "started_at": "2026-12-13T00:30:00Z"})


class IndexAgeTest(unittest.TestCase):
    def age(self, payload, mounted=("/", "/data")):
        with patch.object(index_refresh.os.path, "ismount", side_effect=lambda path: path in mounted), \
                tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resources" / "directory-index.json"
            path.parent.mkdir()
            path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
            return index_refresh.index_age(Path(tmp))

    def test_only_a_complete_index_of_every_mount_has_an_age(self):
        now = time.time()
        old = {"created_at": now - 7200, "complete": True, "rows": []}
        new = {"created_at": now - 60, "complete": True, "rows": []}
        self.assertAlmostEqual(self.age({"mounts": {"/": new, "/data": old}}), 7200, delta=30)
        for payload in ({"mounts": {"/": new, "/data": {**old, "complete": False}}}, {"mounts": {}},
                        {"mounts": []}, {"mounts": {"/": {"complete": True}}}, [], "{",
                        {"mounts": {"/": {**new, "created_at": now + 9999}}}):
            self.assertIsNone(self.age(payload), payload)
        self.assertIsNone(index_refresh.index_age(Path("/nonexistent")))
        # A disk that is gone must not keep the index due forever.
        self.assertAlmostEqual(self.age({"mounts": {"/": new, "/data": {**old, "complete": False}}},
                                        mounted=("/",)), 60, delta=30)


class MainTest(unittest.TestCase):
    def test_the_unit_walks_the_host_and_fails_when_the_walk_is_not_whole(self):
        for complete, code in ((True, 0), (False, 1)):
            with patch("sandbox.resources.remote.LocalProbeAdapter") as adapter, patch("builtins.print"):
                adapter.return_value.observe_reclaim.return_value = {
                    "deep_attribution": {"directory_index": {"complete": complete}}}
                self.assertEqual(index_refresh.main(), code)
            self.assertEqual(adapter.return_value.observe_reclaim.call_args.kwargs, {
                "budget_seconds": index_refresh.SCAN_BUDGET_SECONDS,
                "directory_cache": "refresh", "deep": True})


if __name__ == "__main__":
    unittest.main()
