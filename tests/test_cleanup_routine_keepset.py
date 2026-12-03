"""Spec 090 keep-set routine run, preview and approved apply on a seeded host.

Inventory is seeded and removal goes to a recording provider: no Docker, no
git, no ``/proc`` and no parent environment. ``docker`` and ``git`` answers
come from one injected runner; ``/tmp`` and ``/proc`` are temporary folders.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from sandbox.resources.cleanup_routine import run as routine_run
from sandbox.resources.cleanup_routine.store import RoutineStore
from sandbox.resources.keepset import evidence as ev
from sandbox.resources.keepset import routine as keepset
from sandbox.resources.models import StorageTarget
from sandbox.resources.plans import PlanStore
from sandbox.resources.reclaim_service import ReclaimService

DAY = 86400
REV = "c" * 24
TARGET = StorageTarget("local", "local", "d" * 24)
ANON = "e" * 64
HEAD = "1" * 40
POLICY = {"mode": "keep_set", "dedicated": True,
          "cotenants": [{"name": "miu", "tmp_globs": ["miu-*"]}]}


class Host:
    """Seeded inventory; ``reclaim`` records candidates and reports them removed."""

    def __init__(self, block):
        self.block = block
        self.reclaimed = []

    def target(self):
        return TARGET

    def inventory(self, *, budget_seconds, directory_cache):
        return {"capacity": {"total_bytes": 100, "used_bytes": 50, "available_bytes": 50,
                             "reserved_bytes": 0}, "reclaim": self.block}

    def reclaim(self, candidates, *, run_id, **kwargs):
        self.reclaimed.extend(candidates)
        return {"ok": True, "run_id": run_id, "manifest_path": "x",
                "outcomes": [{"seq": item["seq"], "locator": item["locator"], "status": "removed",
                              "reason": "removed", "bytes": item["bytes"]} for item in candidates],
                "budget_exhausted": False, "reconciled": {},
                "capacity_before": None, "capacity_after": None}

    def lease(self, op, **kwargs):
        return {"ok": True, "leases": {}}


class Runner:
    """Answers docker and git; records every argv; refuses everything else."""

    def __init__(self, old):
        self.old = old
        self.calls = []
        self.engine_up = True

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[0] == "git":
            verb = argv[argv.index("-C") + 2:]
            path = argv[argv.index("-C") + 1]
            if verb[:2] == ["rev-parse", "--verify"]:
                return 0, HEAD + "\n", ""
            if verb[0] == "for-each-ref":
                return 0, f"{HEAD} refs/heads/master\n", ""
            if verb[0] == "symbolic-ref":
                return 1, "", ""
            if verb[:2] == ["reflog", "show"]:
                return 0, "push\n" if verb[-1] != "HEAD" else "reset: moving\n", ""
            if verb[:3] == ["rev-parse", "-q", "--verify"]:
                return 1, "", ""
            if verb[0] == "status":
                return 0, " M index.php\n" if "dirty" in path else "", ""
            raise AssertionError(argv)
        if argv[0] != "docker":
            return 127, "", "not available in tests"
        if not self.engine_up:
            return 1, "", "Cannot connect to the Docker daemon"
        args = argv[1:]
        if args[:1] == ["version"]:
            return 0, "29.0.0\n", ""
        if args[:2] == ["ps", "-aq"]:
            return 0, "", ""
        if args[:2] == ["volume", "ls"]:
            return 0, ANON + "\n", ""
        if args[:2] == ["image", "ls"]:
            return 0, "", ""
        if args[:2] == ["volume", "inspect"]:
            return 0, json.dumps([{"Name": ANON, "Labels": {"com.docker.volume.anonymous": ""},
                                   "CreatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                              time.gmtime(self.old))}]), ""
        if args[1:2] == ["inspect"]:
            return 0, "[]", ""
        if args[:3] == ["system", "df", "--format"]:
            return 0, json.dumps({"Type": "Build Cache", "Size": "10MB"}), ""
        if args[:2] == ["system", "df"]:
            return 1, "", "unsupported"
        if args[:2] == ["volume", "rm"]:
            return 0, args[2] + "\n", ""
        raise AssertionError(argv)

    def removals(self):
        return [c for c in self.calls if c[:3] in (["docker", "volume", "rm"], ["docker", "image", "rm"])
                or "prune" in c]


class KeepSetCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.runtime = self.home / "runtime"
        self.deploy = self.home / "deploy-src"
        self.runtime.mkdir()
        self.deploy.mkdir()
        self.old = time.time() - 11 * DAY
        self.store = RoutineStore(self.runtime / "resources" / "cleanup-routine")
        self.store.write_config({
            "schema": 1, "enabled": True, "cadence": "daily", "timeout": "30min",
            "randomized_delay": "5min", "exclusions": ["lenzora*"], "enabled_revision": REV,
            "enabled_at": "2026-10-01T00:00:00Z", "disabled_at": None,
            "unit": "sandbox-cleanup-routine",
        })
        entries = []
        for name in ("clean-workspace-1", "dirty-workspace-2", "nogit-workspace-3"):
            path = self.deploy / name
            path.mkdir()
            (path / "a.txt").write_text("x" * 32)
            if not name.startswith("nogit"):
                (path / ".git").mkdir()
            for item in (path / "a.txt", path):
                os.utime(item, (self.old, self.old))
            entries.append({
                "name": name, "path": str(path), "size_bytes": 32, "size_state": "measured",
                "mtime": self.old, "is_workspace": True, "is_symlink": False, "containers": [],
                "registry": False, "active_job": False, "indexed": False, "hosted": False,
                "protections": []})
        self.block = {
            "deployment_root": str(self.deploy), "runtime_root": str(self.runtime),
            "entries": entries, "volumes": [], "scratch": [], "leases": {},
            "hosted_sites": [], "index_names": [], "workspace_ids": {}, "status": "complete",
            "truncated": False, "unmeasured_count": 0, "engine_complete": True,
        }
        self.host = Host(self.block)
        self.tmp = self.home / "tmp"
        self.tmp.mkdir()
        for name, stamp in (("old-build", self.old), ("fresh-build", time.time()),
                            ("miu-cache", self.old)):
            (self.tmp / name).mkdir()
            (self.tmp / name / "f").write_text("y")
            os.utime(self.tmp / name / "f", (stamp, stamp))
            os.utime(self.tmp / name, (stamp, stamp))
        self.proc = self.home / "proc"
        (self.proc / "1" / "fd").mkdir(parents=True)
        os.symlink("/", self.proc / "1" / "cwd")
        (self.proc / "net").mkdir()
        (self.proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n")
        self.runner = Runner(self.old)
        self.env = keepset.HostEnv(
            sandbox_home=self.home, run=self.runner, proc_root=str(self.proc),
            tmp_root=str(self.tmp), user_home=self.home / "user", homes_root=self.home / "homes",
            docker_remote_only=False, privileged=False, capacity=lambda: None)
        for name in ("_hosted_pass", "_wildcard_renewal_pass"):
            patcher = patch.object(routine_run, name, return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)

    def service(self):
        return ReclaimService(self.host, PlanStore(self.home / "plans"), target=TARGET)

    def run_once(self, policy=POLICY):
        config = {"resources": {"cleanup_policy": policy}} if policy is not None else {"resources": {}}
        return routine_run.run_routine(
            runtime=self.runtime, store=self.store, service_factory=self.service,
            host_config=config, revision=REV, keepset_env=self.env)

    def reclaimed_names(self):
        return sorted(Path(item["locator"]).name for item in self.host.reclaimed)


class RoutineRun(KeepSetCase):
    def test_removes_only_clean_idle_owned_items(self):
        payload = self.run_once()
        record = payload["run"]
        self.assertEqual(record["outcome"], "reclaimed", record)
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(self.runner.removals(), [["docker", "volume", "rm", ANON]])
        self.assertFalse((self.tmp / "old-build").exists())
        self.assertTrue((self.tmp / "fresh-build").exists())
        self.assertTrue((self.tmp / "miu-cache").exists())
        block = record["keep_set"]
        kept = block["checkouts"]["kept_by_reason"]
        self.assertEqual(kept["uncommitted"]["count"], 1)
        self.assertEqual(kept["unverifiable"]["count"], 1)
        self.assertEqual(kept["uncommitted"]["bytes"], 32)
        self.assertEqual(record["skipped_reasons"]["kept_uncommitted"], 1)
        self.assertEqual(block["run_index"], 1)
        self.assertIn("legacy_globs", block)
        self.assertIn("attribution", block)
        manifest = self.runtime / "resources" / "deletions" / f"{record['run_id']}.jsonl"
        rows = [json.loads(line) for line in manifest.read_text().splitlines()]
        removed = {row["identity"] for row in rows if row.get("status") == "removed"}
        self.assertEqual(removed, {f"volume:{ANON}", f"tmp:{self.tmp / 'old-build'}"})
        self.assertLess(len(json.dumps(record)), 64 * 1024)
        self.assertFalse(any(arg in ("-f", "--force") for call in self.runner.removals()
                             for arg in call if call[1] in ("volume", "image")))

    def test_missing_safety_evidence_removes_nothing_and_names_it(self):
        shutil.rmtree(self.proc)
        record = self.run_once()["run"]
        self.assertEqual((record["outcome"], record["reason"]), ("refused", "safety_evidence_missing"))
        self.assertIn("process_table", record["keep_set"]["evidence"]["missing"])
        self.assertEqual(self.host.reclaimed, [])
        self.assertEqual(self.runner.removals(), [])
        self.assertTrue((self.tmp / "old-build").exists())
        self.assertIsNone(record["manifest"])

    def test_engine_lost_after_planning_stops_without_host_removals(self):
        original = keepset.execute

        def drop_engine(*args, **kwargs):
            self.runner.engine_up = False
            return original(*args, **kwargs)

        with patch.object(keepset, "execute", side_effect=drop_engine):
            record = self.run_once()["run"]
        self.assertEqual(record["outcome"], "refused")
        self.assertEqual(record["reason"], "safety_evidence_lost")
        self.assertEqual(self.runner.removals(), [])
        self.assertTrue((self.tmp / "old-build").exists())

    def test_pinned_checkout_is_kept(self):
        ev.write_pins(self.env.store_root, {"clean-workspace-1": {"pinned_at": "t"}})
        self.run_once()
        self.assertEqual(self.reclaimed_names(), [])

    def test_pin_added_after_planning_keeps_the_checkout_and_starts_no_probe_run(self):
        original = keepset.execute

        def pin_then_execute(*args, **kwargs):
            ev.write_pins(self.env.store_root, {"clean-workspace-1": {"pinned_at": "t"}})
            return original(*args, **kwargs)

        with patch.object(keepset, "execute", side_effect=pin_then_execute):
            record = self.run_once()["run"]
        self.assertEqual(self.host.reclaimed, [])
        self.assertEqual(record["skipped_reasons"].get("pinned"), 1)
        manifest = self.runtime / "resources" / "deletions" / f"{record['run_id']}.jsonl"
        rows = [json.loads(line) for line in manifest.read_text().splitlines()]
        self.assertIn(("skipped", "pinned"), {(row.get("status"), row.get("reason")) for row in rows
                                               if "clean-workspace-1" in str(row.get("path"))})

    def test_invalid_policy_refuses_and_touches_nothing(self):
        record = self.run_once({"mode": "sweep"})["run"]
        self.assertEqual((record["outcome"], record["reason"]), ("refused", "cleanup_policy_invalid"))
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.host.reclaimed, [])

    def test_legacy_globs_reported_for_seven_runs_only(self):
        for index in range(7):
            self.store.write_run({"schema": 1, "run_id": f"{index:032x}", "outcome": "nothing_to_do",
                                  "started_at": "2026-12-01T00:00:00Z",
                                  "ended_at": "2026-12-01T00:01:00Z", "keep_set": {}})
        block = self.run_once()["run"]["keep_set"]
        self.assertEqual(block["run_index"], 8)
        self.assertNotIn("legacy_globs", block)

    def test_absent_policy_keeps_the_legacy_pass(self):
        with patch.object(keepset, "plan_keepset", side_effect=AssertionError("keep-set ran")):
            record = self.run_once(policy=None)["run"]
        self.assertNotIn("keep_set", record)
        self.assertEqual(self.runner.calls, [])


class OneTime(KeepSetCase):
    def test_preview_refuses_without_a_policy(self):
        with self.assertRaises(keepset.OperationRefused) as caught:
            keepset.preview(self.service(), self.env, host_config={"resources": {}})
        self.assertEqual(caught.exception.code, "cleanup_policy_absent")

    def test_apply_removes_only_the_approved_subset(self):
        config = {"resources": {"cleanup_policy": POLICY}}
        preview = keepset.preview(self.service(), self.env, host_config=config)
        self.assertEqual(self.runner.removals(), [])
        self.assertEqual(self.host.reclaimed, [])
        identities = {row["identity"] for row in keepset.read_preview(self.env, preview["plan_id"])["items"]}
        self.assertIn(f"tmp:{self.tmp / 'old-build'}", identities)
        self.assertIn(f"volume:{ANON}", identities)
        report = keepset.apply_approved(
            self.service(), self.env, host_config=config, plan_id=preview["plan_id"],
            approved=[f"tmp:{self.tmp / 'old-build'}", "tmp:/not/previewed"])
        self.assertEqual(report["removed"], 1)
        self.assertEqual(report["not_in_preview"], ["tmp:/not/previewed"])
        self.assertFalse((self.tmp / "old-build").exists())
        self.assertEqual(self.runner.removals(), [])
        self.assertEqual(self.host.reclaimed, [])

    def test_finished_job_workspace_needs_its_containers_approved(self):
        path = self.deploy / "job-workspace-4"
        (path / ".git").mkdir(parents=True)
        os.utime(path, (self.old, self.old))
        self.block["entries"].append({
            "name": path.name, "path": str(path), "size_bytes": 64, "size_state": "measured",
            "mtime": self.old, "is_workspace": True, "is_symlink": False, "registry": False,
            "active_job": False, "indexed": False, "hosted": False, "protections": [],
            "finished_job_idle": True,
            "containers": [{"id": "c1", "name": "c1", "running": True,
                            "project": "sandbox-job-workspace-4"}]})
        config = {"resources": {"cleanup_policy": POLICY}}
        plan_id = keepset.preview(self.service(), self.env, host_config=config)["plan_id"]
        rows = keepset.read_preview(self.env, plan_id)["items"]
        workspace = next(row for row in rows if row["kind"] == "worktree" and row["locator"] == str(path))
        self.assertEqual(workspace["containers"], ["container:c1"])
        report = keepset.apply_approved(self.service(), self.env, host_config=config,
                                        plan_id=plan_id, approved=[workspace["identity"]])
        self.assertEqual(report["removed"], 0)
        self.assertEqual(report["skipped_reasons"].get("incompletely_approved"), 1)
        self.assertEqual(self.host.reclaimed, [])
        report = keepset.apply_approved(self.service(), self.env, host_config=config,
                                        plan_id=plan_id, approved=[workspace["identity"], "container:c1"])
        self.assertEqual([item["locator"] for item in self.host.reclaimed], [str(path)])
        self.assertEqual(self.host.reclaimed[0]["stop_containers"], ["c1"])

    def test_changed_item_is_not_removed(self):
        config = {"resources": {"cleanup_policy": POLICY}}
        preview = keepset.preview(self.service(), self.env, host_config=config)
        target = self.tmp / "old-build"
        os.utime(target / "f", (self.old + 60, self.old + 60))
        report = keepset.apply_approved(self.service(), self.env, host_config=config,
                                        plan_id=preview["plan_id"], approved=[f"tmp:{target}"])
        self.assertEqual(report["removed"], 0)
        self.assertTrue(target.exists())


if __name__ == "__main__":
    unittest.main()
