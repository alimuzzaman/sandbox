"""Opt-in removal of idle dirty ``deploy-src`` checkouts (``reap_dirty_deploy_src_after``).

Off by default: an ``uncommitted`` checkout is kept exactly as before. When a
host sets it, only an ``uncommitted`` checkout directly under ``deploy-src``
(never ``hosts``) whose activity time is readable, not in the future and idle
past ``max(idle_window, reap_dirty_deploy_src_after)`` may go; ``unpushed``
and ``unverifiable`` are never relaxed, and every other keep reason still
holds, at planning and again just before removal.

Seeded hosts and injected runners only: no Docker, no git, no ``/proc``.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from sandbox.resources.keepset import evidence as ev
from sandbox.resources.keepset import policy as kp
from sandbox.resources.keepset import routine as keepset

import tests.test_cleanup_routine_keepset as routine_base

DAY = 86400
NOW = 1_800_000_000.0


def parse(**fields):
    return kp.parse_policy({"resources": {"cleanup_policy": {"mode": "keep_set", **fields}}})


class ParsePolicy(unittest.TestCase):
    MESSAGE = "cleanup_policy.reap_dirty_deploy_src_after must be a duration >= 24h, like 7d"

    def test_absent_is_disabled(self):
        policy = parse()
        self.assertIsNone(policy.reap_dirty_deploy_src_after_seconds)
        self.assertTrue(policy.valid)
        self.assertIsNone(kp.parse_policy(None).reap_dirty_deploy_src_after_seconds)
        self.assertIsNone(policy.to_dict()["reap_dirty_deploy_src_after_seconds"])

    def test_seven_days(self):
        policy = parse(reap_dirty_deploy_src_after="7d")
        self.assertEqual(policy.reap_dirty_deploy_src_after_seconds, 604800)
        self.assertTrue(policy.valid)
        self.assertEqual(policy.to_dict()["reap_dirty_deploy_src_after_seconds"], 604800)

    def test_the_floor_is_accepted(self):
        self.assertEqual(parse(reap_dirty_deploy_src_after="24h").reap_dirty_deploy_src_after_seconds,
                         86400)

    def test_below_the_floor_is_an_error(self):
        for value in ("12h", "23h", "1h", "3600s"):
            with self.subTest(value=value):
                policy = parse(reap_dirty_deploy_src_after=value)
                self.assertIsNone(policy.reap_dirty_deploy_src_after_seconds)
                self.assertFalse(policy.valid)
                self.assertIn(self.MESSAGE, policy.errors)

    def test_invalid_values_are_errors(self):
        for value in ("soon", "7", "-7d", "0d", "400d", 7, True, ["7d"], {"d": 7}):
            with self.subTest(value=value):
                policy = parse(reap_dirty_deploy_src_after=value)
                self.assertIsNone(policy.reap_dirty_deploy_src_after_seconds)
                self.assertIn(self.MESSAGE, policy.errors)

    def test_other_fields_are_unchanged(self):
        policy = parse(reap_dirty_deploy_src_after="7d", idle_window="48h")
        self.assertEqual(policy.idle_window_seconds, 2 * DAY)
        self.assertEqual(policy.errors, ())


class GitKeep(unittest.TestCase):
    """``_git_keep`` and ``dirty_deploy_src_reapable`` on a temporary home."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.deploy = self.home / "deploy-src"
        self.deploy.mkdir()
        self.env = keepset.HostEnv(sandbox_home=self.home, run=self._no_run,
                                   wall=lambda: NOW, monotonic=time.monotonic)
        self.state = ("uncommitted", "untracked_files")
        patcher = patch.object(keepset.ev, "git_state", side_effect=lambda path, run: self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _no_run(argv, timeout):
        raise AssertionError(argv)

    def checkout(self, relative: str, age_days: float, root: Path | None = None) -> Path:
        path = (root or self.deploy) / relative
        (path / ".git").mkdir(parents=True)
        (path / "check-logs").mkdir()
        (path / "check-output.tar.gz").write_text("x")
        stamp = NOW - age_days * DAY
        for item in (path / "check-logs", path / "check-output.tar.gz", path):
            os.utime(item, (stamp, stamp))
        # Git metadata is not work: a fresh .git must not make it look recent.
        os.utime(path / ".git", (NOW, NOW))
        return path

    def keep(self, path, policy):
        check = keepset._git_keep(self.env, {}, time.monotonic() + 60, policy)
        return check(SimpleNamespace(path=str(path)), False)

    def test_default_keeps_an_idle_dirty_checkout(self):
        path = self.checkout("ws-1", 30)
        for policy in (parse(), kp.HostCleanupPolicy(), None):
            with self.subTest(policy=policy):
                self.assertEqual(self.keep(path, policy), "uncommitted")
                self.assertFalse(keepset.dirty_deploy_src_reapable(self.env, policy, str(path)))

    def test_opt_in_releases_an_idle_dirty_checkout(self):
        path = self.checkout("ws-1", 8)
        policy = parse(reap_dirty_deploy_src_after="7d")
        self.assertIsNone(self.keep(path, policy))
        self.assertTrue(keepset.dirty_deploy_src_reapable(self.env, policy, str(path)))
        # The finished-job flag does not widen it.
        check = keepset._git_keep(self.env, {}, time.monotonic() + 60, policy)
        self.assertIsNone(check(SimpleNamespace(path=str(path)), True))

    def test_opt_in_keeps_a_checkout_younger_than_the_threshold(self):
        path = self.checkout("ws-1", 3)
        self.assertEqual(self.keep(path, parse(reap_dirty_deploy_src_after="7d")), "uncommitted")

    def test_the_idle_window_wins_when_longer(self):
        path = self.checkout("ws-1", 8)
        policy = parse(reap_dirty_deploy_src_after="7d", idle_window="10d")
        self.assertEqual(self.keep(path, policy), "uncommitted")
        self.assertIsNone(self.keep(self.checkout("ws-2", 11), policy))

    def test_unreadable_or_future_activity_keeps_it(self):
        path = self.checkout("ws-1", 30)
        policy = parse(reap_dirty_deploy_src_after="7d")
        with patch.object(keepset.ev, "activity_mtime", return_value=None):
            self.assertEqual(self.keep(path, policy), "uncommitted")
        with patch.object(keepset.ev, "activity_mtime", return_value=NOW + 3600):
            self.assertEqual(self.keep(path, policy), "uncommitted")
        future = self.checkout("ws-2", -1)
        self.assertEqual(self.keep(future, policy), "uncommitted")

    def test_unpushed_and_unverifiable_are_never_relaxed(self):
        path = self.checkout("ws-1", 30)
        policy = parse(reap_dirty_deploy_src_after="7d")
        for state in (("unpushed", "stash_present"), ("unpushed", "local_commits_in_reflog"),
                      ("unpushed", "branch_moved_locally"), ("unverifiable", "head_unreadable"),
                      ("unverifiable", "no_git_metadata")):
            with self.subTest(state=state):
                self.state = state
                self.assertEqual(self.keep(path, policy), state[0])

    def test_clean_is_unchanged(self):
        self.state = ("clean", "materialized_commit")
        path = self.checkout("ws-1", 0)
        self.assertIsNone(self.keep(path, None))
        self.assertIsNone(self.keep(path, parse(reap_dirty_deploy_src_after="7d")))

    def test_only_direct_deploy_src_children_qualify(self):
        policy = parse(reap_dirty_deploy_src_after="7d")
        outside_root = self.home / "elsewhere"
        cases = {
            "outside": self.checkout("ws-out", 30, root=outside_root),
            "runtime": self.checkout("wp-1", 30, root=self.home / "runtime"),
            "hosts_child": self.checkout("hosts/site-1", 30),
            "nested": self.checkout("ws-parent/ws-child", 30),
        }
        hosts = self.deploy / "hosts"
        os.utime(hosts, (NOW - 30 * DAY, NOW - 30 * DAY))
        cases["hosts_itself"] = hosts
        for name, path in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.keep(path, policy), "uncommitted")

    def test_symlinks_never_qualify(self):
        policy = parse(reap_dirty_deploy_src_after="7d")
        target_out = self.checkout("ws-target", 30, root=self.home / "elsewhere")
        link_out = self.deploy / "link-out"
        os.symlink(target_out, link_out)
        target_in = self.checkout("ws-real", 30)
        link_in = self.deploy / "link-in"
        os.symlink(target_in, link_in)
        # A path outside deploy-src that resolves inside it.
        link_from_outside = self.home / "alias"
        os.symlink(target_in, link_from_outside)
        for path in (link_out, link_in, link_from_outside):
            with self.subTest(path=path.name):
                self.assertEqual(self.keep(path, policy), "uncommitted")
        self.assertIsNone(self.keep(target_in, policy))

    def test_a_symlinked_sandbox_home_still_matches(self):
        real = self.home / "real-home"
        (real / "deploy-src").mkdir(parents=True)
        alias = self.home / "home-alias"
        os.symlink(real, alias)
        self.env.sandbox_home = alias
        path = self.checkout("ws-1", 8, root=real / "deploy-src")
        policy = parse(reap_dirty_deploy_src_after="7d")
        self.assertIsNone(self.keep(path, policy))
        self.assertIsNone(self.keep(alias / "deploy-src" / "ws-1", policy))


# --------------------------------------------------------------------------
# A seeded keep-set host: planning, the run, and revalidation before removal
# --------------------------------------------------------------------------

OPT_IN = dict(routine_base.POLICY, reap_dirty_deploy_src_after="7d")
DIRTY = "dirty-workspace-2"


class Runner(routine_base.Runner):
    """The seeded runner plus a stash or a local commit per checkout name."""

    def __init__(self, old):
        super().__init__(old)
        self.stash = set()
        self.local_commit = set()

    def __call__(self, argv, timeout):
        if argv[0] == "git":
            verb = argv[argv.index("-C") + 2:]
            name = Path(argv[argv.index("-C") + 1]).name
            if verb[:3] == ["rev-parse", "-q", "--verify"] and name in self.stash:
                self.calls.append(list(argv))
                return 0, "f" * 40 + "\n", ""
            if verb[:2] == ["reflog", "show"] and verb[-1] == "HEAD" and name in self.local_commit:
                self.calls.append(list(argv))
                return 0, "checkout: moving\ncommit: local work\n", ""
        return super().__call__(argv, timeout)


class SeededHost(routine_base.KeepSetCase):
    def setUp(self):
        super().setUp()
        self.runner = Runner(self.old)
        self.env.run = self.runner
        self.dirty = self.deploy / DIRTY

    def age(self, name: str, days: float) -> None:
        stamp = time.time() - days * DAY
        path = self.deploy / name
        for item in (path / "a.txt", path):
            os.utime(item, (stamp, stamp))
        for entry in self.block["entries"]:
            if entry["name"] == name:
                entry["mtime"] = stamp

    def entry(self, name: str) -> dict:
        return next(entry for entry in self.block["entries"] if entry["name"] == name)

    def kept(self, record) -> dict:
        return record["keep_set"]["checkouts"]["kept_by_reason"]


class Planning(SeededHost):
    def test_default_keeps_a_thirty_day_dirty_checkout(self):
        self.age(DIRTY, 30)
        record = self.run_once()["run"]
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(self.kept(record)["uncommitted"]["count"], 1)
        self.assertEqual(record["keep_set"]["policy"]["reap_dirty_deploy_src_after_seconds"], None)

    def test_opt_in_removes_an_idle_dirty_checkout_and_keeps_unverifiable(self):
        record = self.run_once(OPT_IN)["run"]
        self.assertEqual(record["outcome"], "reclaimed", record)
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1", DIRTY])
        kept = self.kept(record)
        self.assertNotIn("uncommitted", kept)
        self.assertEqual(kept["unverifiable"]["count"], 1)
        self.assertEqual(record["keep_set"]["policy"]["reap_dirty_deploy_src_after_seconds"],
                         7 * DAY)

    def test_opt_in_keeps_a_dirty_checkout_younger_than_the_threshold(self):
        self.age(DIRTY, 3)
        record = self.run_once(OPT_IN)["run"]
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(self.kept(record)["uncommitted"]["count"], 1)

    def test_opt_in_keeps_unreadable_or_future_activity(self):
        for stamp in (None, time.time() + 3600):
            with self.subTest(stamp=stamp):
                self.host.reclaimed.clear()
                with patch.object(keepset.ev, "activity_mtime", return_value=stamp):
                    self.run_once(OPT_IN)
                self.assertNotIn(DIRTY, self.reclaimed_names())

    def test_opt_in_never_relaxes_unpushed_work(self):
        self.age(DIRTY, 30)
        for marker in ("stash", "local_commit"):
            with self.subTest(marker=marker):
                self.host.reclaimed.clear()
                self.runner.stash.clear()
                self.runner.local_commit.clear()
                getattr(self.runner, marker).add(DIRTY)
                record = self.run_once(OPT_IN)["run"]
                self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
                self.assertEqual(self.kept(record)["unpushed"]["count"], 1)

    def test_opt_in_keeps_a_pinned_dirty_checkout(self):
        ev.write_pins(self.env.store_root, {DIRTY: {"pinned_at": "t"}})
        record = self.run_once(OPT_IN)["run"]
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(self.kept(record)["pinned"]["count"], 1)

    def test_opt_in_keeps_a_dirty_checkout_a_process_uses(self):
        proc = self.proc / "2"
        (proc / "fd").mkdir(parents=True)
        os.symlink(str(self.dirty), proc / "cwd")
        record = self.run_once(OPT_IN)["run"]
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(self.kept(record)["in_use"]["count"], 1)

    def test_opt_in_keeps_a_dirty_checkout_with_an_active_job_or_container(self):
        for field, value in (("active_job", True), ("containers", [{"id": "c" * 64, "name": "/other-wp", "running": False,
                                           "project": "sandbox-other", "labels": {}}])):
            with self.subTest(field=field):
                self.host.reclaimed.clear()
                entry = self.entry(DIRTY)
                original = entry[field]
                entry[field] = value
                try:
                    self.run_once(OPT_IN)
                finally:
                    entry[field] = original
                self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])

    def test_opt_in_never_relaxes_the_hosts_tree(self):
        hosts = self.deploy / "hosts"
        (hosts / ".git").mkdir(parents=True)
        (hosts / "dirty-site").mkdir()
        os.utime(hosts, (self.old, self.old))
        self.block["entries"].append({
            "name": "hosts", "path": str(hosts), "size_bytes": 32, "size_state": "measured",
            "mtime": self.old, "is_workspace": False, "is_symlink": False, "containers": [],
            "registry": False, "active_job": False, "indexed": False, "hosted": True,
            "protections": []})
        self.run_once(OPT_IN)
        self.assertNotIn("hosts", self.reclaimed_names())


class Revalidation(SeededHost):
    """Changes between planning and removal keep the checkout."""

    def run_with(self, change):
        original = keepset.execute

        def change_then_execute(*args, **kwargs):
            change()
            return original(*args, **kwargs)

        with patch.object(keepset, "execute", side_effect=change_then_execute):
            return self.run_once(OPT_IN)["run"]

    def test_a_stash_after_planning_keeps_it(self):
        record = self.run_with(lambda: self.runner.stash.add(DIRTY))
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(record["skipped_reasons"].get("unpushed"), 1)

    def test_a_local_commit_after_planning_keeps_it(self):
        record = self.run_with(lambda: self.runner.local_commit.add(DIRTY))
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(record["skipped_reasons"].get("unpushed"), 1)

    def test_a_recent_file_after_planning_keeps_it(self):
        def touch():
            (self.dirty / "new-output.log").write_text("fresh")

        record = self.run_with(touch)
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(record["skipped_reasons"].get("uncommitted"), 1)

    def test_unverifiable_after_planning_keeps_it(self):
        record = self.run_with(lambda: shutil.rmtree(self.dirty / ".git"))
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(record["skipped_reasons"].get("unverifiable"), 1)

    def test_the_revalidator_alone_needs_the_policy(self):
        item = {"seq": 1, "kind": "worktree", "locator": str(self.dirty), "display_name": DIRTY,
                "class": "ORPHAN", "reason": "orphan", "bytes": 32, "mtime": self.old}
        opt_in = kp.parse_policy({"resources": {"cleanup_policy": OPT_IN}})
        default = kp.parse_policy({"resources": {"cleanup_policy": routine_base.POLICY}})
        for policy, expected in ((None, "uncommitted"), (default, "uncommitted"), (opt_in, None)):
            with self.subTest(policy=policy and policy.reap_dirty_deploy_src_after_seconds):
                check = keepset.probe_revalidator(self.env, deadline=time.monotonic() + 60,
                                                  policy=policy)
                self.assertEqual(check(item), expected)


if __name__ == "__main__":
    unittest.main()
