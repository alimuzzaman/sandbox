"""Spec 090 host-local pass: no run-long reclaim guard, kind-scoped revalidation.

A live run on a remote held the exclusive reclaim guard for the whole
host-local pass, so every checkout publication (``sb job-start --remote``,
which takes the guard shared) was refused for as long as the pass ran. The
same pass re-ran the engine check and the privileged ``/proc`` scan for
every ``/tmp`` file. These tests pin the fix: only ``deploy-src`` items take
the guard, one at a time, and local-file kinds skip the engine and reuse a
process snapshot for at most ``busy_ttl`` seconds.
"""

from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from sandbox.resources.host_guard import try_reclaim_guard
from sandbox.resources.keepset import apply as ap
from sandbox.resources.keepset import policy as kp
from sandbox.resources.keepset import routine as keepset
from sandbox.resources.keepset.policy import KeepSetItem, evidence_digest

import tests.test_keepset_apply as apply_base
import tests.test_keepset_orphan_sweepers as orphan_base

NON_DEPLOY_SRC_KINDS = ("volume", "image", "build_cache", "tmp", "orphan_wp_dir",
                        "orphan_follow_work", "expired_plan")


def _shared_guard_free(runtime: Path) -> bool:
    """What ``managed_checkout_publication`` would see right now."""
    with try_reclaim_guard(runtime=runtime, shared=True) as acquired:
        return acquired


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


class Forbidden:
    """A runner or source that must not be called."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list = []

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        raise AssertionError(f"{self.name} called: {args!r}")


class GuardDuringRemoval(orphan_base.OrphanHost):
    """A shared guard (checkout publication) succeeds while the pass removes items."""

    def observe_removals(self):
        seen: dict[str, list[bool]] = {}
        original = ap._remove

        def watched(item, **kwargs):
            seen.setdefault(item.kind, []).append(_shared_guard_free(self.runtime))
            return original(item, **kwargs)

        return seen, patch.object(ap, "_remove", side_effect=watched)

    def test_publication_is_not_locked_out_by_the_host_pass(self):
        seen, watcher = self.observe_removals()
        with watcher:
            record = self.run_once()["run"]
        self.assertEqual(record["outcome"], "reclaimed", record)
        for kind in ("volume", "tmp", "orphan_wp_dir", "orphan_follow_work", "expired_plan"):
            self.assertEqual(seen.get(kind), [True], kind)
        # The deploy-src lock is removed under the guard, held for that item only.
        self.assertEqual(seen.get("admission_lock"), [False])
        self.assertTrue(_shared_guard_free(self.runtime))
        for path in (self.orphan_lock, self.wp_orphan, self.follow_orphan, self.plan_expired,
                     self.tmp / "old-build"):
            self.assertFalse(path.exists(), path)

    def test_a_publication_holding_the_guard_skips_only_deploy_src_items(self):
        original = keepset.execute

        def publish_during_execute(*args, **kwargs):
            with try_reclaim_guard(runtime=self.runtime, shared=True) as acquired:
                self.assertTrue(acquired)
                return original(*args, **kwargs)

        with patch.object(keepset, "execute", side_effect=publish_during_execute):
            record = self.run_once()["run"]
        for path in (self.wp_orphan, self.follow_orphan, self.plan_expired, self.tmp / "old-build"):
            self.assertFalse(path.exists(), path)
        self.assertIn(["docker", "volume", "rm", orphan_base.routine_base.ANON], self.runner.removals())
        self.assertTrue(self.orphan_lock.exists())
        rows = [row for row in self.manifest_rows(record)
                if row["identity"] == f"admission_lock:{self.orphan_lock}"]
        self.assertEqual([(row["phase"], row["status"], row["reason"]) for row in rows],
                         [("outcome", "skipped", "host_reclaim_busy")])
        self.assertEqual(record["skipped_reasons"].get("host_reclaim_busy"), 1)


class GuardSelection(orphan_base.OrphanHost):
    """Every host-local kind: which ones the routine guards, and only per item."""

    def items(self):
        return [KeepSetItem(kind, str(self.home / kind), "sandbox", "dedicated_host", "remove",
                            "idle") for kind in ap.APPLY_KINDS]

    def test_only_deploy_src_kinds_take_the_guard_and_only_while_entered(self):
        result = keepset.KeepSetRun(policy=kp.parse_policy(orphan_base.CONFIG), missing=[],
                                    planned={}, block={}, docker={}, tmp={}, pins={},
                                    busy=frozenset(), host_plan=kp.KeepSetPlan(tuple(self.items()), None))
        captured = {}

        def capture(items, **kwargs):
            captured.update(kwargs, items=list(items))
            # The pass itself holds nothing.
            captured["free_during_pass"] = _shared_guard_free(self.runtime)
            return {"outcomes": [], "stopped": None, "budget_exhausted": False}

        with patch.object(keepset, "apply_items", side_effect=capture):
            keepset.execute(self.service(), result, self.env, run_id="a" * 32,
                            trigger="scheduled_routine", deadline=time.monotonic() + 60)
        self.assertTrue(captured["free_during_pass"])
        guard = captured["item_guard"]
        for item in captured["items"]:
            with self.subTest(kind=item.kind):
                held = guard(item)
                if item.kind in NON_DEPLOY_SRC_KINDS:
                    self.assertIsNone(held)
                    continue
                self.assertIn(item.kind, ap.DEPLOY_SRC_KINDS)
                with ExitStack() as stack:
                    self.assertTrue(stack.enter_context(held))
                    self.assertFalse(_shared_guard_free(self.runtime))
                self.assertTrue(_shared_guard_free(self.runtime))
        self.assertEqual({item.kind for item in captured["items"]} - set(NON_DEPLOY_SRC_KINDS),
                         set(ap.DEPLOY_SRC_KINDS))


class LocalKindsSkipTheEngine(orphan_base.OrphanHost):
    """``tmp``, ``admission_lock`` and ``expired_plan`` revalidate without Docker."""

    def test_no_engine_call_or_image_refs_for_local_kinds(self):
        planned = {item.identity: item for item in self.plan().host_plan.items
                   if item.decision == "remove"}
        wanted = [planned[f"tmp:{self.tmp / 'old-build'}"],
                  planned[f"admission_lock:{self.orphan_lock}"],
                  planned[f"expired_plan:{self.plan_expired}"]]
        run, refs, engine_safety = Forbidden("run"), Forbidden("image_refs"), Forbidden("safety")
        local_calls = []
        busy_calls = []
        policy = kp.parse_policy(orphan_base.CONFIG)
        revalidate = ap.Revalidator(
            policy=policy, run=run, now=time.time, pins=lambda: {},
            busy_paths=lambda: busy_calls.append(1) or frozenset(),
            safety=engine_safety, local_safety=lambda: local_calls.append(1) or None,
            uid=os.getuid(), tmp_root=str(self.tmp), sandbox_home=self.home, image_refs=refs)
        self.assertEqual([revalidate(item) for item in wanted], [None, None, None])
        self.assertEqual((run.calls, refs.calls, engine_safety.calls), ([], [], []))
        self.assertEqual(len(local_calls), 3)
        self.assertEqual(len(busy_calls), 3)

    def test_the_routine_local_safety_makes_no_engine_call(self):
        self.runner.calls.clear()
        self.assertIsNone(keepset._safety_check(self.env, engine=False)())
        self.assertEqual(self.runner.calls, [])
        self.assertIsNone(keepset._safety_check(self.env)())
        self.assertEqual([call[:2] for call in self.runner.calls], [["docker", "version"]])
        self.runner.engine_up = False
        self.assertEqual(keepset._safety_check(self.env)(), "container_engine")


class MountsOnly:
    """The removal step's mount-table read; any other command fails the test."""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[0] == "findmnt":
            return 0, "/\n", ""
        raise AssertionError(f"unexpected command: {argv!r}")


class BusySnapshot(unittest.TestCase):
    """At most one ``/proc`` scan per ``busy_ttl`` across consecutive ``/tmp`` items."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.manifest = self.dir / "deletions" / "run.jsonl"
        self.manifest.parent.mkdir()
        self.tmp = self.dir / "tmp"
        self.tmp.mkdir()
        self.busy = frozenset()
        self.scans = 0
        self.clock = Clock()

    def scan(self):
        self.scans += 1
        return self.busy

    def make(self, name):
        path = self.tmp / name
        path.mkdir()
        (path / "f").write_text("x")
        os.utime(path / "f", (apply_base.OLD, apply_base.OLD))
        os.utime(path, (apply_base.OLD, apply_base.OLD))
        info = path.lstat()
        return KeepSetItem("tmp", str(path), "sandbox", "dedicated_host", "remove", "idle_tmp",
                           bytes=1, digest=evidence_digest(info.st_ino, apply_base.OLD, info.st_uid),
                           extra={"device": info.st_dev, "inode": info.st_ino})

    def revalidator(self, busy_ttl):
        return ap.Revalidator(policy=apply_base.POLICY, run=Forbidden("run"),
                              now=lambda: apply_base.NOW, pins=lambda: {}, busy_paths=self.scan,
                              safety=Forbidden("safety"), local_safety=lambda: None,
                              tmp_root=str(self.tmp), image_refs=Forbidden("image_refs"),
                              busy_ttl=busy_ttl, clock=self.clock)

    def apply(self, items, revalidate, run):
        return ap.apply_items(items, run_id="r1", manifest=self.manifest, revalidate=revalidate,
                              run=run, policy=apply_base.POLICY, deadline=time.monotonic() + 120)

    def test_two_hundred_tmp_items_share_one_scan_inside_the_ttl(self):
        items = [self.make(f"build-{index}") for index in range(200)]
        run = MountsOnly()
        result = self.apply(items, self.revalidator(2.0), run)
        self.assertEqual([o["status"] for o in result["outcomes"]], ["removed"] * 200)
        self.assertEqual(self.scans, 1)
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertFalse([call for call in run.calls if call[0] != "findmnt"])

    def test_a_scan_older_than_the_ttl_is_read_again_and_protects_the_item(self):
        first, second = self.make("first"), self.make("second")
        revalidate = self.revalidator(2.0)
        self.assertIsNone(revalidate(first))
        self.busy = frozenset({second.locator})
        # Still inside the TTL: the snapshot is reused.
        self.clock.value += 1.9
        self.assertIsNone(revalidate(second))
        self.assertEqual(self.scans, 1)
        # Past the TTL: a fresh scan sees the process and keeps the item.
        self.clock.value += 0.1
        self.assertEqual(revalidate(second), "in_use")
        self.assertEqual(self.scans, 2)
        # A clock that went backwards never reuses the snapshot.
        self.clock.value -= 10
        self.assertEqual(revalidate(second), "in_use")
        self.assertEqual(self.scans, 3)

    def test_ttl_zero_scans_for_every_item(self):
        items = [self.make(f"build-{index}") for index in range(3)]
        revalidate = self.revalidator(0.0)
        reasons = []
        for item in items:
            reasons.append(revalidate(item))
            self.busy = frozenset({items[-1].locator})
        self.assertEqual(reasons, [None, None, "in_use"])
        self.assertEqual(self.scans, 3)
        # The default is a fresh scan per item too.
        default = ap.Revalidator(policy=apply_base.POLICY, run=Forbidden("run"),
                                 now=lambda: apply_base.NOW, pins=lambda: {}, busy_paths=self.scan,
                                 safety=lambda: None, tmp_root=str(self.tmp))
        before = self.scans
        default(items[0])
        default(items[0])
        self.assertEqual(self.scans - before, 2)

    def test_a_lost_scan_is_never_cached(self):
        item = self.make("only")

        def lost():
            self.scans += 1
            raise ap.EvidenceLost("process_table")

        revalidate = ap.Revalidator(policy=apply_base.POLICY, run=Forbidden("run"),
                                    now=lambda: apply_base.NOW, pins=lambda: {}, busy_paths=lost,
                                    safety=lambda: None, tmp_root=str(self.tmp), busy_ttl=2.0,
                                    clock=self.clock)
        for _ in range(2):
            with self.assertRaises(ap.EvidenceLost):
                revalidate(item)
        self.assertEqual(self.scans, 2)
        self.assertTrue(Path(item.locator).exists())


class HeavyKindsScanFresh(orphan_base.OrphanHost):
    """Orphan directories never reuse a snapshot, even inside the TTL."""

    def test_orphan_dir_reads_the_process_table_again(self):
        planned = {item.identity: item for item in self.plan().host_plan.items
                   if item.decision == "remove"}
        scans = []
        clock = Clock()
        revalidate = ap.Revalidator(
            policy=kp.parse_policy(orphan_base.CONFIG), run=self.runner, now=time.time,
            pins=lambda: {}, busy_paths=lambda: scans.append(1) or frozenset(),
            safety=lambda: None, local_safety=lambda: None, uid=os.getuid(),
            tmp_root=str(self.tmp), sandbox_home=self.home, busy_ttl=2.0, clock=clock)
        self.assertIsNone(revalidate(planned[f"expired_plan:{self.plan_expired}"]))
        self.assertIsNone(revalidate(planned[f"orphan_wp_dir:{self.wp_orphan}"]))
        self.assertEqual(len(scans), 2)


if __name__ == "__main__":
    unittest.main()
