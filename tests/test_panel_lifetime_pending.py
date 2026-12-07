"""A listing job that is still running is loading, not unavailable."""
from __future__ import annotations

import hashlib
import base64
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from sandbox.hosting import panel_lifetime as pl

NOW = 1_800_000_000
KEY = "sandbox-host-marketing-production"


def listing_payload(remote):
    return {"ok": True, "remote": remote, "stacks": [], "unclassified": [KEY], "invalid": []}


class ScriptedCache:
    """A LifetimeCache whose fetch returns the next scripted outcome."""

    def __init__(self, outcomes, **kwargs):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.jobs = []
        self.clock = [100.0]
        self.cache = pl.LifetimeCache(self.fetch, clock=lambda: self.clock[0],
                                      submit=self.jobs.append, **kwargs)

    def fetch(self, remote):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return listing_payload(remote) if outcome == "listing" else outcome

    def snap(self):
        return self.cache.snapshot(["r1"], NOW)["r1"]

    def drain(self):
        while self.jobs:
            self.jobs.pop()()


class LifetimeCachePendingTest(unittest.TestCase):
    def test_first_load_stays_loading_while_job_runs_then_resolves(self):
        s = ScriptedCache([pl.PENDING, pl.PENDING, "listing"], ttl=60, poll=10)
        self.assertIsNone(s.snap())
        s.drain()
        self.assertIsNone(s.snap())  # not unavailable
        self.assertEqual(pl.lookup(s.snap(), KEY)["reason"], "loading")
        self.assertEqual(s.jobs, [])  # next poll not due yet
        s.clock[0] += 10
        self.assertIsNone(s.snap())
        self.assertEqual(len(s.jobs), 1)
        s.drain()
        self.assertIsNone(s.snap())
        s.clock[0] += 10
        s.snap()
        s.drain()
        listing = s.snap()
        self.assertTrue(listing["available"])
        self.assertEqual(listing["records"][KEY]["reason"], "no_record")
        self.assertEqual(s.calls, 3)
        self.assertEqual(s.cache._pending, {})
        s.clock[0] += 59
        s.snap()
        self.assertEqual(s.jobs, [])  # back on the normal TTL

    def test_refresh_while_job_runs_keeps_the_previous_listing(self):
        s = ScriptedCache(["listing", pl.PENDING, pl.PENDING], ttl=60, poll=10)
        s.snap()
        s.drain()
        before = s.snap()
        self.assertTrue(before["available"])
        s.clock[0] += 60
        s.snap()
        s.drain()  # the refresh reports a running job
        self.assertEqual(s.snap(), before)
        s.clock[0] += 10
        s.snap()
        s.drain()
        self.assertEqual(s.snap(), before)

    def test_terminal_failure_and_exception_are_unavailable(self):
        for outcome in (None, OSError("down"), {"ok": False, "remote": "r1"}):
            with self.subTest(outcome=outcome):
                s = ScriptedCache([pl.PENDING, outcome], ttl=60, poll=10)
                s.snap()
                s.drain()
                s.clock[0] += 10
                s.snap()
                s.drain()
                listing = s.snap()
                self.assertFalse(listing["available"])
                self.assertEqual(listing["partial_reasons"], ["lifetime_unavailable:r1"])
                self.assertEqual(s.cache._pending, {})
                s.clock[0] += 59
                s.snap()
                self.assertEqual(s.jobs, [])  # retried on the TTL, not the poll
                s.clock[0] += 1
                s.snap()
                self.assertEqual(len(s.jobs), 1)

    def test_pending_too_long_becomes_unavailable(self):
        s = ScriptedCache([pl.PENDING] * 10, ttl=60, poll=10, pending_max=25)
        s.snap()
        s.drain()  # first sighting at t=100
        for _ in range(3):
            s.clock[0] += 10
            s.snap()
            s.drain()
        listing = s.snap()  # t=130: past the 25 s bound
        self.assertFalse(listing["available"])
        self.assertEqual(listing["partial_reasons"], ["lifetime_unavailable:r1"])
        self.assertEqual(s.cache._pending, {})

    def test_pending_too_long_replaces_a_previous_listing(self):
        s = ScriptedCache(["listing"] + [pl.PENDING] * 10, ttl=60, poll=10, pending_max=15)
        s.snap()
        s.drain()
        s.clock[0] += 60
        for _ in range(3):
            s.snap()
            s.drain()
            s.clock[0] += 10
        self.assertFalse(s.snap()["available"])

    def test_polls_are_bounded_while_pending(self):
        s = ScriptedCache([pl.PENDING] * 10, ttl=60, poll=10)
        s.snap()
        s.drain()
        for _ in range(50):  # many panel requests inside one poll interval
            s.snap()
            s.clock[0] += 0.1
        self.assertEqual(s.jobs, [])
        self.assertEqual(s.calls, 1)
        s.clock[0] += 10
        for _ in range(5):
            s.snap()
        self.assertEqual(len(s.jobs), 1)  # one in flight at most

    def test_pending_is_never_stored_as_a_result(self):
        s = ScriptedCache([pl.PENDING], ttl=60, poll=10)
        s.snap()
        s.drain()
        self.assertNotIn("r1", s.cache._results)


class FetcherPendingTest(unittest.TestCase):
    """The fetcher reports PENDING only for a job it has seen alive."""

    def setUp(self):
        self.job = "c" * 32
        self.request = None
        self.lifecycle = "queued"
        self.exit_code = 0
        self.calls = []
        self.body = json.dumps(listing_payload("joined")).encode()

    def run_command(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[1] == "host":
            self.request = argv[argv.index("--request-id") + 1]
            value = {"ok": True, "status": "accepted", "job_id": self.job, "request_id": self.request}
        elif argv[1] == "job-status":
            value = {"ok": True, "job_id": self.job, "request_id": self.request,
                     "lifecycle": self.lifecycle, "exit_code": self.exit_code,
                     "output_completeness": "complete", "output": [{
                         "stream": "stdout", "available": True, "complete": 1,
                         "bytes_stored": len(self.body),
                         "sha256": hashlib.sha256(self.body).hexdigest()}]}
        else:
            value = {"ok": True, "job_id": self.job, "stream": "stdout", "encoding": "base64",
                     "data": base64.b64encode(self.body).decode(), "has_more": False}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(value), stderr="")

    def test_queued_and_running_keep_the_job_then_resolve(self):
        fetch = pl.stack_list_fetcher(Path("/checkout/sb"), run=self.run_command)
        self.assertIs(fetch("joined"), pl.PENDING)
        first = self.request
        self.lifecycle = "running"
        self.assertIs(fetch("joined"), pl.PENDING)
        self.lifecycle = "succeeded"
        self.assertEqual(fetch("joined"), listing_payload("joined"))
        self.assertEqual(sum(c[1] == "host" for c in self.calls), 1)
        self.assertEqual(self.request, first)

    def test_terminal_lifecycles_are_failures(self):
        for lifecycle in ("failed", "timed_out", "cancelled", "interrupted"):
            with self.subTest(lifecycle=lifecycle):
                self.calls.clear()
                fetch = pl.stack_list_fetcher(Path("/checkout/sb"), run=self.run_command)
                self.lifecycle = "running"
                self.assertIs(fetch("joined"), pl.PENDING)
                self.lifecycle = lifecycle
                self.assertIsNone(fetch("joined"))
                self.lifecycle = "running"
                self.assertIs(fetch("joined"), pl.PENDING)
                self.assertEqual(sum(c[1] == "host" for c in self.calls), 2)  # released

    def test_nonzero_exit_is_a_failure(self):
        fetch = pl.stack_list_fetcher(Path("/checkout/sb"), run=self.run_command)
        self.lifecycle, self.exit_code = "succeeded", 2
        self.assertIsNone(fetch("joined"))

    def test_lost_job_past_the_age_bound_is_resubmitted(self):
        fetch = pl.stack_list_fetcher(Path("/checkout/sb"), run=self.run_command)
        clock = [1000.0]
        with mock.patch.object(pl.time, "monotonic", lambda: clock[0]):
            self.assertIs(fetch("joined"), pl.PENDING)
            first = self.request
            clock[0] += pl.PENDING_MAX_SECONDS + 1
            fetch("joined")
        self.assertNotEqual(self.request, first)

    def test_cache_with_real_fetcher_never_reports_unavailable_while_running(self):
        fetch = pl.stack_list_fetcher(Path("/checkout/sb"), run=self.run_command)
        jobs, clock = [], [0.0]
        cache = pl.LifetimeCache(fetch, clock=lambda: clock[0], submit=jobs.append, poll=10)
        self.lifecycle = "running"
        for _ in range(3):
            self.assertIsNone(cache.snapshot(["joined"], NOW)["joined"])
            while jobs:
                jobs.pop()()
            self.assertIsNone(cache.snapshot(["joined"], NOW)["joined"])
            clock[0] += 10
        self.lifecycle = "succeeded"
        cache.snapshot(["joined"], NOW)
        while jobs:
            jobs.pop()()
        self.assertTrue(cache.snapshot(["joined"], NOW)["joined"]["available"])
        self.assertEqual(sum(c[1] == "host" for c in self.calls), 1)


if __name__ == "__main__":
    unittest.main()
