"""The host reclaim guard is held per checkout and names its holder.

Incident 3493281c: a keep-set reclaim of 75 checkouts held the exclusive
``reclaim-host.lock`` for the whole batch, so every checkout publication
(``sb job-start --remote``) failed with ``checkout_guard_held`` for over 15
minutes, and the refusal named no holder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from sandbox.resources import host_guard, remote
from sandbox.workspaces import checkout as checkout_mod
from sandbox.workspaces import content

HOLDER_TEXT = re.compile(r"^held by checkout_reclaim pid=%d for \d+s$" % os.getpid())


class ProbeBatch(unittest.TestCase):
    """The shipped probe body, exec'd in process as the host runs it."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.deploy = self.home / "deploy-src"
        self.runtime = self.home / "runtime"
        self.paths = []
        for index in range(3):
            path = self.deploy / f"proj-workspace-{index}"
            (path / "src").mkdir(parents=True)
            (path / "src" / "f").write_text("x")
            self.paths.append(path)

    def scope(self, *, teardown, sleep=None, reconcile=None, **extra):
        request = {"action": "reclaim", "run_id": "c" * 32, "budget_seconds": 60,
                   "candidates": [{"seq": n + 1, "kind": "worktree", "locator": str(path),
                                   "reason": "orphan", "remove_containers": []}
                                  for n, path in enumerate(self.paths)]}
        source = remote._program(request).split("\nACTIONS = {", 1)[0]
        scope = {}
        exec(source, scope)  # noqa: S102 -- the shipped probe body
        clock = SimpleNamespace(monotonic=time.monotonic, time=time.time,
                                sleep=sleep or time.sleep)
        scope.update(HOME=self.home, DEPLOY=self.deploy, RUNTIME=self.runtime,
                     DELETION_DIR=self.runtime / "deletions", hosted_site_names=lambda: set(),
                     reconcile_after_removal=reconcile or (lambda *a: {}),
                     run=lambda *a: (0, "", ""), read_mount_points=lambda: ["/"],
                     teardown_workspace_stack=teardown, time=clock, **extra)
        return scope

    def run_reclaim(self, scope):
        with mock.patch("sandbox.jobs.registry.read_resource_index", return_value={"jobs": []}):
            return scope["reclaim_run"]()

    def publish_now(self):
        with host_guard.try_reclaim_guard(runtime=self.runtime, shared=True) as acquired:
            return acquired

    def test_publication_gets_in_between_checkout_removals(self):
        during, between, waited = [], [], []

        def teardown(*_args, **_kwargs):
            # Mid-removal: the exclusive guard keeps a publisher out and names
            # this run as its holder.
            during.append((self.publish_now(), host_guard.describe_holder(self.runtime)))
            return {"ok": True}

        def sleep(seconds):
            if seconds == 0.123:
                # The gap between two workspace removals: a publisher takes the
                # shared guard and holds it briefly; the reclaim waits for it.
                between.append(self.publish_now())
                hold = threading.Event()

                def publisher():
                    with host_guard.try_reclaim_guard(runtime=self.runtime, shared=True) as ok:
                        waited.append(ok)
                        hold.set()
                        time.sleep(0.3)
                thread = threading.Thread(target=publisher)
                thread.start()
                hold.wait(2)
                self.addCleanup(thread.join, 5)
                return None
            return time.sleep(seconds)

        scope = self.scope(teardown=teardown, sleep=sleep, RECLAIM_GUARD_GAP_SECONDS=0.123)
        started = time.monotonic()
        result = self.run_reclaim(scope)
        self.assertGreaterEqual(time.monotonic() - started, 0.25)
        self.assertEqual([item["status"] for item in result["outcomes"]], ["removed"] * 3)
        self.assertTrue(all(not path.exists() for path in self.paths))
        self.assertEqual(len(during), 3)
        for acquired, holder in during:
            self.assertFalse(acquired)
            self.assertRegex(holder, HOLDER_TEXT)
        self.assertEqual(between, [True, True])
        self.assertEqual(waited, [True, True])
        # Released and cleared after the run.
        self.assertTrue(self.publish_now())
        self.assertEqual(host_guard.reclaim_guard_path(self.runtime).stat().st_size, 0)

    def test_records_are_reconciled_per_checkout_under_the_guard(self):
        calls = []

        def reconcile(paths, ids, sweep=True):
            calls.append((sorted(paths), sweep, self.publish_now()))
            return {"registry_removed": 1, "index_removed": 0, "index_pending": 0,
                    "leases_removed": 0, "status": "complete"}

        scope = self.scope(teardown=lambda *a, **k: {"ok": True}, reconcile=reconcile,
                           RECLAIM_GUARD_GAP_SECONDS=0.0)
        result = self.run_reclaim(scope)
        self.assertEqual(calls, [([str(path)], False, False) for path in self.paths])
        self.assertEqual(result["reconciled"]["registry_removed"], 3)
        self.assertEqual(result["reconciled"]["status"], "complete")

    def test_guard_held_past_the_wait_skips_then_stops_without_removing(self):
        teardown = mock.Mock(return_value={"ok": True})
        scope = self.scope(teardown=teardown, RECLAIM_GUARD_WAIT_SECONDS=0.1)
        with host_guard.try_reclaim_guard(runtime=self.runtime, holder="keepset_reclaim") as held:
            self.assertTrue(held)
            result = self.run_reclaim(scope)
        self.assertEqual([(item["status"], item["reason"]) for item in result["outcomes"]],
                         [("skipped", "host_reclaim_busy")] * 3)
        teardown.assert_not_called()
        self.assertTrue(all(path.exists() for path in self.paths))


class PublicationRefusal(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.runtime = self.home / "runtime"
        (self.home / "deploy-src").mkdir()
        self.checkout = self.home / "deploy-src" / "proj-workspace-1"
        patcher = mock.patch.object(host_guard, "host_runtime", return_value=self.runtime)
        patcher.start()
        self.addCleanup(patcher.stop)
        wait = mock.patch.object(content, "PUBLICATION_GUARD_WAIT_SECONDS", 0.1)
        wait.start()
        self.addCleanup(wait.stop)

    def refusal(self):
        with self.assertRaises(checkout_mod.WorkspaceMaterializationError) as caught:
            with checkout_mod._checkout_admission(self.checkout):
                with content.managed_checkout_publication(self.checkout):
                    self.fail("published while the reclaim guard was held")
        return caught.exception

    def test_refusal_names_the_reclaim_holder_and_renders_on_the_controller(self):
        from sandbox.transports.remote_jobs import _materialization_failure, _workspace_busy_error

        request = {"action": "reclaim", "run_id": "d" * 32, "budget_seconds": 30, "candidates": []}
        scope = {}
        exec(remote._program(request).split("\nACTIONS = {", 1)[0], scope)  # noqa: S102
        scope.update(RUNTIME=self.runtime)
        descriptor = scope["take_reclaim_guard"]()
        self.assertIsNotNone(descriptor)
        try:
            record = json.loads(host_guard.reclaim_guard_path(self.runtime).read_text())
            self.assertEqual(set(record), {"holder", "pid", "started_at"})
            error = self.refusal()
        finally:
            scope["release_reclaim_guard"](descriptor)
        self.assertEqual(error.code, "workspace_materialization_busy")
        self.assertEqual(error.detail["busy_cause"], "checkout_guard_held")
        self.assertRegex(error.detail["reason"], HOLDER_TEXT)
        self.assertIn("held by checkout_reclaim", str(error))
        self.assertNotIn(str(self.home), json.dumps(error.detail) + str(error))
        stdout = json.dumps({"ok": False, "code": error.code, "error": str(error),
                             "detail": error.detail})
        message, retryable, detail = _materialization_failure(stdout)
        self.assertTrue(retryable)
        self.assertRegex(message, r"^workspace_materialization_busy \(checkout_guard_held\) "
                                  r"\(held by checkout_reclaim pid=\d+ for \d+s\)$")
        busy = _workspace_busy_error(message, detail)
        self.assertTrue(busy.transient)
        self.assertEqual(host_guard.reclaim_guard_path(self.runtime).stat().st_size, 0)

    def test_unknown_or_corrupt_holder_still_refuses_with_the_bare_cause(self):
        path = host_guard.reclaim_guard_path(self.runtime)
        bad = [b"", b"{not json", b"[1]", b"\xff\xfe", b"x" * 4096,
               json.dumps({"holder": "../etc/passwd", "pid": os.getpid(), "started_at": 1}).encode(),
               json.dumps({"holder": "checkout_reclaim", "pid": True, "started_at": 1}).encode(),
               json.dumps({"holder": "checkout_reclaim", "pid": os.getpid(),
                           "started_at": "now"}).encode()]
        for raw in bad:
            with self.subTest(raw=raw[:24]):
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                descriptor = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                    os.ftruncate(descriptor, 0)
                    os.pwrite(descriptor, raw, 0)
                    self.assertIsNone(host_guard.describe_holder(self.runtime))
                    error = self.refusal()
                finally:
                    os.close(descriptor)
                self.assertEqual(error.detail, {"busy_cause": "checkout_guard_held"})
                self.assertEqual(str(error), "workspace admission lock is unavailable")


class HolderRecord(unittest.TestCase):
    def setUp(self):
        self.runtime = Path(tempfile.mkdtemp()).resolve() / "runtime"
        self.addCleanup(shutil.rmtree, self.runtime.parent, ignore_errors=True)

    def test_exclusive_holder_writes_and_clears_a_safe_record(self):
        with host_guard.try_reclaim_guard(runtime=self.runtime, holder="ci_teardown") as held:
            self.assertTrue(held)
            record = host_guard.read_holder(self.runtime, now=time.time() + 12)
            self.assertEqual(record["holder"], "ci_teardown")
            self.assertEqual(record["pid"], os.getpid())
            self.assertGreaterEqual(record["age_seconds"], 11)
        self.assertIsNone(host_guard.read_holder(self.runtime))
        self.assertEqual(host_guard.reclaim_guard_path(self.runtime).stat().st_size, 0)

    def test_shared_holder_writes_nothing_and_a_dead_pid_is_stale(self):
        path = host_guard.reclaim_guard_path(self.runtime)
        with host_guard.try_reclaim_guard(runtime=self.runtime, shared=True) as held:
            self.assertTrue(held)
            self.assertEqual(path.stat().st_size, 0)
        path.write_text(json.dumps({"holder": "checkout_reclaim", "pid": 2 ** 22 + 7,
                                    "started_at": time.time()}))
        self.assertIsNone(host_guard.read_holder(self.runtime))

    def test_missing_guard_reads_as_no_holder(self):
        self.assertIsNone(host_guard.read_holder(self.runtime))
        self.assertIsNone(host_guard.describe_holder(self.runtime))

    def test_shared_wait_gets_in_once_the_exclusive_holder_releases(self):
        ready = threading.Event()

        def reclaim():
            with host_guard.try_reclaim_guard(runtime=self.runtime) as held:
                self.assertTrue(held)
                ready.set()
                time.sleep(0.3)
        thread = threading.Thread(target=reclaim)
        thread.start()
        ready.wait(2)
        with host_guard.try_reclaim_guard(runtime=self.runtime, shared=True) as quick:
            self.assertFalse(quick)
        with host_guard.try_reclaim_guard(runtime=self.runtime, shared=True,
                                          wait_seconds=3) as waited:
            self.assertTrue(waited)
        thread.join(5)

    def test_probe_record_matches_the_shared_reader(self):
        program = remote._REMOTE_PROGRAM
        self.assertIn('RECLAIM_GUARD_NAME = "%s"' % host_guard.GUARD_NAME, program)
        holder = re.search(r'RECLAIM_GUARD_HOLDER = "([^"]+)"', program).group(1)
        self.assertRegex(holder, host_guard.HOLDER_KIND)
        for key in ("holder", "pid", "started_at"):
            self.assertIn('"%s"' % key, program)


if __name__ == "__main__":
    unittest.main()
