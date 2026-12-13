"""Spec 090 keep-set host-local orphan sweepers on a seeded host.

Stale ``deploy-src`` admission locks, unregistered ``runtime/wp-*``
directories, orphan follow work directories and expired plan files. Docker,
``findmnt`` and ``/proc`` answers come from the seeded runner and folders of
:mod:`tests.test_cleanup_routine_keepset`; nothing reaches a real engine.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import time

from sandbox.resources.keepset import apply as ap
from sandbox.resources.keepset import evidence as ev
from sandbox.resources.keepset import policy as kp
from sandbox.resources.keepset import routine as keepset

import tests.test_cleanup_routine_keepset as routine_base

DAY = 86400
CONFIG = {"resources": {"cleanup_policy": routine_base.POLICY}}
CID = "f" * 64


def _age(root: Path, stamp: float) -> None:
    """Set every mtime in ``root`` (and ``root`` itself) to ``stamp``."""
    for current, directories, files in os.walk(root, topdown=False):
        for name in files + directories:
            os.utime(os.path.join(current, name), (stamp, stamp), follow_symlinks=False)
    os.utime(root, (stamp, stamp))


class WithContainers:
    """The seeded runner plus containers (running or stopped) with bind mounts."""

    def __init__(self, inner, rows):
        self.inner, self.rows = inner, {row["Id"]: row for row in rows}

    def __call__(self, argv, timeout):
        if list(argv) == ["docker", "ps", "-aq", "--no-trunc"]:
            self.inner.calls.append(list(argv))
            return 0, "".join(key + "\n" for key in self.rows), ""
        if list(argv[:3]) == ["docker", "container", "inspect"] and all(key in self.rows for key in argv[3:]):
            self.inner.calls.append(list(argv))
            return 0, json.dumps([self.rows[key] for key in argv[3:]]), ""
        return self.inner(argv, timeout)


class OrphanHost(routine_base.KeepSetCase):
    def setUp(self):
        super().setUp()
        # deploy-src: one orphan lock, one lock whose checkout is present.
        self.orphan_lock = self.deploy / f".sandbox-admission-{'0' * 32}.lock"
        self.live_lock = self.deploy / (
            f".sandbox-admission-{ev.admission_key(self.deploy, 'clean-workspace-1')}.lock")
        for lock in (self.orphan_lock, self.live_lock):
            lock.write_text("")
            os.chmod(lock, 0o600)
            os.utime(lock, (self.old, self.old))
        # runtime/wp-*: one registered, one orphan.
        (self.runtime / "registry.json").write_text(json.dumps({"version": 2, "instances": {
            "/p::default": {"root": "/p", "label": "default", "instance": "kept"}}}))
        self.wp_kept = self.runtime / "wp-kept"
        self.wp_orphan = self.runtime / "wp-gone"
        for directory in (self.wp_kept, self.wp_orphan):
            (directory / "wp-content" / "uploads").mkdir(parents=True)
            (directory / "wp-config.php").write_text("<?php\n")
            _age(directory, self.old)
        # follow store: one declared follow, one whose declaration was removed.
        follow = self.runtime / "hosting" / "follow"
        for name in ("follows", "locks", "work/live/repos/app", "work/xsn/repos/app"):
            (follow / name).mkdir(parents=True, exist_ok=True)
        (follow / "follows" / "live.json").write_text("{}")
        (follow / "work" / "xsn" / "repos" / "app" / "README").write_text("x")
        self.follow_live = follow / "work" / "live"
        self.follow_orphan = follow / "work" / "xsn"
        _age(follow / "work", self.old)
        # resource plans: one expired, one not, one without an expiry.
        plans = self.runtime / "resource-plans"
        plans.mkdir()
        self.plan_expired = plans / ("a" * 32 + ".json")
        self.plan_current = plans / ("b" * 32 + ".json")
        self.plan_receipt = plans / ("c" * 32 + ".run.json")
        stamp = lambda value: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))
        self.plan_expired.write_text(json.dumps({"expires_at": stamp(time.time() - DAY),
                                                 "state": "planned"}))
        self.plan_current.write_text(json.dumps({"expires_at": stamp(time.time() + DAY),
                                                 "state": "planned"}))
        self.plan_receipt.write_text(json.dumps({"run_id": "c" * 32}))
        for plan in (self.plan_expired, self.plan_current):
            os.utime(plan, (self.old, self.old))
        os.utime(self.plan_receipt, (time.time() - 2 * DAY,) * 2)

    def identities(self):
        return {
            f"admission_lock:{self.orphan_lock}", f"orphan_wp_dir:{self.wp_orphan}",
            f"orphan_follow_work:{self.follow_orphan}", f"expired_plan:{self.plan_expired}",
        }

    def plan(self):
        policy = kp.parse_policy(CONFIG)
        return keepset.plan_keepset(self.service(), policy, self.env, budget_seconds=60, persist=False)

    def decisions(self):
        return {item.identity: (item.decision, item.reason) for item in self.plan().host_plan.items
                if item.kind in kp.ORPHAN_KINDS}

    def manifest_rows(self, record):
        path = self.runtime / "resources" / "deletions" / f"{record['run_id']}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]


class Selection(OrphanHost):
    def test_each_kind_is_planned_only_when_orphaned(self):
        decisions = self.decisions()
        removable = {key for key, (decision, _reason) in decisions.items() if decision == "remove"}
        self.assertEqual(removable, self.identities())
        self.assertEqual(decisions[f"admission_lock:{self.live_lock}"], ("keep", "checkout_present"))
        self.assertEqual(decisions[f"orphan_wp_dir:{self.wp_kept}"], ("keep", "registered_instance"))
        self.assertEqual(decisions[f"orphan_follow_work:{self.follow_live}"], ("keep", "follow_declared"))
        self.assertEqual(decisions[f"expired_plan:{self.plan_current}"], ("keep", "unexpired"))
        # No expiry: kept for the longer of the idle window and seven days.
        self.assertEqual(decisions[f"expired_plan:{self.plan_receipt}"], ("keep", "recent"))

    def test_an_unreadable_registry_keeps_every_wp_dir(self):
        (self.runtime / "registry.json").write_text("{")
        decisions = self.decisions()
        self.assertEqual(decisions[f"orphan_wp_dir:{self.wp_orphan}"], ("keep", "registry_unreadable"))
        self.assertEqual(decisions[f"orphan_wp_dir:{self.wp_kept}"], ("keep", "registry_unreadable"))

    def test_a_registry_entry_without_an_instance_keeps_every_wp_dir(self):
        (self.runtime / "registry.json").write_text(json.dumps({"instances": {"/p::default": {}}}))
        self.assertEqual(self.decisions()[f"orphan_wp_dir:{self.wp_orphan}"],
                         ("keep", "registry_unreadable"))

    def test_a_container_mount_keeps_the_wp_dir_even_when_stopped(self):
        self.env.run = WithContainers(self.runner, [{
            "Id": CID, "Name": "/old-wp", "State": {"Running": False}, "Config": {"Labels": {}},
            "Mounts": [{"Type": "bind", "Source": str(self.wp_orphan), "Destination": "/var/www/html"}]}])
        self.assertEqual(self.decisions()[f"orphan_wp_dir:{self.wp_orphan}"], ("keep", "container_use"))

    def test_a_process_inside_keeps_the_wp_dir(self):
        (self.proc / "2").mkdir()
        os.symlink(str(self.wp_orphan / "wp-content"), self.proc / "2" / "cwd")
        self.assertEqual(self.decisions()[f"orphan_wp_dir:{self.wp_orphan}"], ("keep", "in_use"))

    def test_a_lease_pin_or_recent_write_keeps_the_wp_dir(self):
        leases = self.runtime / "resources" / "leases"
        leases.mkdir(parents=True)
        (leases / "gone.json").write_text(json.dumps({"name": "gone"}))
        self.assertEqual(self.decisions()[f"orphan_wp_dir:{self.wp_orphan}"], ("keep", "leased"))
        (leases / "gone.json").unlink()
        ev.write_pins(self.env.store_root, {f"orphan_wp_dir:{self.wp_orphan}": {}})
        self.assertEqual(self.decisions()[f"orphan_wp_dir:{self.wp_orphan}"], ("keep", "pinned"))
        ev.write_pins(self.env.store_root, {})
        (self.wp_orphan / "wp-content" / "uploads" / "new.jpg").write_text("x")
        self.assertEqual(self.decisions()[f"orphan_wp_dir:{self.wp_orphan}"], ("keep", "recent"))

    def test_an_unreadable_follows_dir_keeps_every_work_dir(self):
        follows = self.runtime / "hosting" / "follow" / "follows"
        os.chmod(follows, 0)
        self.addCleanup(os.chmod, follows, 0o700)
        if os.access(follows, os.R_OK):
            self.skipTest("running with privileges that read any directory")
        decisions = self.decisions()
        self.assertEqual(decisions[f"orphan_follow_work:{self.follow_orphan}"], ("keep", "follows_unreadable"))

    def test_a_held_follow_lock_keeps_the_work_dir(self):
        lock = self.runtime / "hosting" / "follow" / "locks" / "xsn.apply"
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.decisions()[f"orphan_follow_work:{self.follow_orphan}"],
                         ("keep", "follow_lock_held"))

    def test_a_symlinked_runtime_child_is_never_selected(self):
        outside = self.home / "outside"
        outside.mkdir()
        _age(outside, self.old)
        os.symlink(outside, self.runtime / "wp-linked")
        decisions = self.decisions()
        self.assertEqual(decisions[f"orphan_wp_dir:{self.runtime / 'wp-linked'}"], ("keep", "symlink"))

    def test_an_in_progress_plan_is_kept(self):
        self.plan_expired.write_text(json.dumps({"expires_at": "2020-01-01T00:00:00Z",
                                                 "state": "in_progress"}))
        self.assertEqual(self.decisions()[f"expired_plan:{self.plan_expired}"], ("keep", "plan_in_progress"))


class Preview(OrphanHost):
    def test_preview_lists_every_orphan_and_removes_nothing(self):
        preview = keepset.preview(self.service(), self.env, host_config=CONFIG)
        listed = {row["identity"] for row in keepset.read_preview(self.env, preview["plan_id"])["items"]}
        self.assertTrue(self.identities() <= listed)
        self.assertNotIn(f"admission_lock:{self.live_lock}", listed)
        for path in (self.orphan_lock, self.wp_orphan, self.follow_orphan, self.plan_expired):
            self.assertTrue(path.exists(), path)

    def test_apply_preview_removes_only_the_approved_orphans(self):
        plan_id = keepset.preview(self.service(), self.env, host_config=CONFIG)["plan_id"]
        approved = [f"admission_lock:{self.orphan_lock}", f"expired_plan:{self.plan_expired}"]
        report = keepset.apply_approved(self.service(), self.env, host_config=CONFIG,
                                        plan_id=plan_id, approved=approved)
        self.assertEqual(report["removed"], 2, report)
        self.assertFalse(self.orphan_lock.exists())
        self.assertFalse(self.plan_expired.exists())
        for path in (self.live_lock, self.wp_orphan, self.follow_orphan, self.plan_current):
            self.assertTrue(path.exists(), path)
        report = keepset.apply_approved(
            self.service(), self.env, host_config=CONFIG, plan_id=plan_id,
            approved=[f"orphan_wp_dir:{self.wp_orphan}", f"orphan_follow_work:{self.follow_orphan}"])
        self.assertEqual(report["removed"], 2, report)
        self.assertFalse(self.wp_orphan.exists())
        self.assertFalse(self.follow_orphan.exists())
        self.assertTrue(self.wp_kept.exists())
        self.assertTrue(self.follow_live.exists())

    def test_an_orphan_changed_since_the_preview_is_kept(self):
        plan_id = keepset.preview(self.service(), self.env, host_config=CONFIG)["plan_id"]
        os.utime(self.wp_orphan / "wp-config.php", (self.old + 60, self.old + 60))
        report = keepset.apply_approved(self.service(), self.env, host_config=CONFIG,
                                        plan_id=plan_id, approved=[f"orphan_wp_dir:{self.wp_orphan}"])
        self.assertEqual(report["removed"], 0)
        self.assertTrue(self.wp_orphan.exists())


class RoutineRun(OrphanHost):
    def test_the_run_removes_every_orphan_and_logs_intent_and_outcome(self):
        record = self.run_once()["run"]
        for path in (self.orphan_lock, self.wp_orphan, self.follow_orphan, self.plan_expired):
            self.assertFalse(path.exists(), path)
        for path in (self.live_lock, self.wp_kept, self.follow_live, self.plan_current, self.plan_receipt):
            self.assertTrue(path.exists(), path)
        rows = self.manifest_rows(record)
        for identity in self.identities():
            phases = [(row["phase"], row.get("status")) for row in rows if row["identity"] == identity]
            self.assertEqual(phases, [("intent", None), ("outcome", "removed")], identity)

    def test_a_held_admission_lock_is_never_unlinked(self):
        descriptor = os.open(self.orphan_lock, os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = self.run_once()["run"]
        self.assertTrue(self.orphan_lock.exists())
        outcome = [row for row in self.manifest_rows(record)
                   if row["identity"] == f"admission_lock:{self.orphan_lock}" and row["phase"] == "outcome"]
        self.assertEqual([(row["status"], row["reason"]) for row in outcome], [("skipped", "active_lock")])

    def test_a_follow_declared_after_planning_keeps_its_work_dir(self):
        original = keepset.execute

        def declare_then_execute(*args, **kwargs):
            (self.runtime / "hosting" / "follow" / "follows" / "xsn.json").write_text("{}")
            return original(*args, **kwargs)

        from unittest.mock import patch
        with patch.object(keepset, "execute", side_effect=declare_then_execute):
            self.run_once()
        self.assertTrue(self.follow_orphan.exists())

    def test_a_registration_after_planning_keeps_the_wp_dir(self):
        original = keepset.execute

        def register_then_execute(*args, **kwargs):
            (self.runtime / "registry.json").write_text(json.dumps({"instances": {
                "/p::default": {"instance": "kept"}, "/q::default": {"instance": "gone"}}}))
            return original(*args, **kwargs)

        from unittest.mock import patch
        with patch.object(keepset, "execute", side_effect=register_then_execute):
            self.run_once()
        self.assertTrue(self.wp_orphan.exists())


class Removal(OrphanHost):
    """The removal step on its own: lock, inode and parent checks."""

    def item(self, kind, path, **extra):
        info = Path(path).lstat()
        return kp.KeepSetItem(kind, str(path), "sandbox", "sandbox_root", "remove", "orphan",
                              extra={"device": info.st_dev, "inode": info.st_ino, **extra})

    def test_a_held_lock_is_skipped_and_a_free_one_unlinked_under_its_lock(self):
        descriptor = os.open(self.orphan_lock, os.O_RDWR)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        item = self.item("admission_lock", self.orphan_lock)
        self.assertEqual(ap._remove_admission_lock(item, sandbox_home=self.home), ("skipped", "active_lock"))
        os.close(descriptor)
        self.assertEqual(ap._remove_admission_lock(item, sandbox_home=self.home), ("removed", "removed"))
        self.assertFalse(self.orphan_lock.exists())

    def test_a_replaced_or_matched_lock_is_kept(self):
        item = self.item("admission_lock", self.orphan_lock)
        # Made while the old lock still exists: after an unlink, ext4 gives the
        # freed inode number to the next file, which then looks unchanged.
        replacement = self.orphan_lock.with_name("replacement")
        replacement.write_text("")
        os.replace(replacement, self.orphan_lock)
        self.assertEqual(ap._remove_admission_lock(item, sandbox_home=self.home), ("skipped", "changed"))
        live = self.item("admission_lock", self.live_lock)
        self.assertEqual(ap._remove_admission_lock(live, sandbox_home=self.home),
                         ("skipped", "checkout_present"))
        self.assertTrue(self.live_lock.exists())

    def test_a_lock_swapped_for_a_symlink_is_never_followed(self):
        item = self.item("admission_lock", self.orphan_lock)
        target = self.home / "victim"
        target.write_text("keep")
        self.orphan_lock.unlink()
        os.symlink(target, self.orphan_lock)
        self.assertEqual(ap._remove_admission_lock(item, sandbox_home=self.home), ("skipped", "unsafe_path"))
        self.assertEqual(target.read_text(), "keep")

    def test_a_busy_registry_lock_keeps_the_wp_dir(self):
        lock = self.runtime / "registry.lock"
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        item = self.item("orphan_wp_dir", self.wp_orphan)
        self.assertEqual(ap._remove_orphan_dir(item, run=self.runner, sandbox_home=self.home, recheck=None),
                         ("skipped", "registry_busy"))
        self.assertTrue(self.wp_orphan.exists())

    def test_a_replaced_directory_or_a_mount_inside_is_kept(self):
        item = self.item("orphan_follow_work", self.follow_orphan)
        mounts = lambda argv, timeout: (0, f"/\n{self.follow_orphan / 'repos'}\n", "")
        self.assertEqual(ap._remove_orphan_dir(item, run=mounts, sandbox_home=self.home, recheck=None),
                         ("skipped", "mount"))
        os.rename(self.follow_orphan, self.home / "moved")
        self.follow_orphan.mkdir()
        self.assertEqual(ap._remove_orphan_dir(item, run=self.runner, sandbox_home=self.home, recheck=None),
                         ("skipped", "changed"))
        self.assertTrue((self.home / "moved" / "repos" / "app" / "README").exists())

    def test_a_held_plan_store_lock_keeps_the_plan(self):
        lock = self.plan_expired.parent / ".lock"
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        item = self.item("expired_plan", self.plan_expired)
        self.assertEqual(ap._remove_expired_plan(item, sandbox_home=self.home, recheck=None),
                         ("skipped", "plan_store_busy"))
        self.assertTrue(self.plan_expired.exists())


if __name__ == "__main__":
    import unittest
    unittest.main()
