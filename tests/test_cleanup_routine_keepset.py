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
from sandbox.resources.keepset import policy as kp
from sandbox.resources.keepset import routine as keepset
from sandbox.resources.models import StorageTarget
from sandbox.resources.plans import PlanStore
from sandbox.resources.reclaim_service import ReclaimService
from sandbox.resources.workspace_teardown import teardown_workspace_stack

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
        self.batches = []
        self.after_batch = None

    def target(self):
        return TARGET

    def inventory(self, *, budget_seconds, directory_cache):
        return {"capacity": {"total_bytes": 100, "used_bytes": 50, "available_bytes": 50,
                             "reserved_bytes": 0}, "reclaim": self.block}

    def reclaim(self, candidates, *, run_id, **kwargs):
        self.reclaimed.extend(candidates)
        self.batches.append([item["locator"] for item in candidates])
        if self.after_batch is not None:
            self.after_batch(len(self.batches))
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
        # project -> {"containers": [...], "volumes": [...], "networks": [...]}
        # of ``docker inspect`` objects; volume name -> container ids using it.
        self.stacks = {}
        self.volume_users = {}
        self.untracked = set()

    def _stack_rows(self, kind):
        return {str(row.get("Id") or row.get("Name")): row
                for stack in self.stacks.values() for row in stack.get(kind, ())}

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
                if "dirty" in path:
                    return 0, " M index.php\n", ""
                return 0, "?? notes.txt\n" if Path(path).name in self.untracked else "", ""
            raise AssertionError(argv)
        if argv[0] == "findmnt":
            # A host whose only mount is the root.
            return 0, "/\n", ""
        if argv[0] != "docker":
            return 127, "", "not available in tests"
        if not self.engine_up:
            return 1, "", "Cannot connect to the Docker daemon"
        args = argv[1:]
        if args[:1] == ["version"]:
            return 0, "29.0.0\n", ""
        label = "label=com.docker.compose.project="
        if args[:3] == ["ps", "-a", "--format"]:
            return 0, "".join(f"{name}\n" for name, stack in self.stacks.items()
                              if stack.get("containers")), ""
        if args[:3] == ["volume", "ls", "--format"]:
            return 0, "".join(f"{name}\n" for name, stack in self.stacks.items()
                              if stack.get("volumes")), ""
        if args[:3] == ["network", "ls", "--format"]:
            return 0, "".join(f"{name}\n" for name, stack in self.stacks.items()
                              if stack.get("networks")), ""
        if args[:3] == ["ps", "-aq", "--no-trunc"] and "--filter" in args:
            value = args[args.index("--filter") + 1]
            if value.startswith(label):
                rows = self.stacks.get(value[len(label):], {}).get("containers", ())
                return 0, "".join(row["Id"] + "\n" for row in rows), ""
            if value.startswith("volume="):
                return 0, "".join(f"{c}\n" for c in self.volume_users.get(value[7:], ())), ""
            return 0, "", ""
        if args[:3] == ["volume", "ls", "-q"] and "--filter" in args:
            rows = self.stacks.get(args[-1][len(label):], {}).get("volumes", ())
            return 0, "".join(row["Name"] + "\n" for row in rows), ""
        if args[:3] == ["network", "ls", "-q"]:
            rows = self.stacks.get(args[-1][len(label):], {}).get("networks", ())
            return 0, "".join(row["Id"] + "\n" for row in rows), ""
        for noun, kind in (("container", "containers"), ("network", "networks"), ("volume", "volumes")):
            known = self._stack_rows(kind)
            if args[:2] == [noun, "inspect"] and all(key in known for key in args[2:]):
                return 0, json.dumps([known[key] for key in args[2:]]), ""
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

    def run_once(self, policy=POLICY, **overrides):
        config = {"resources": {"cleanup_policy": policy}} if policy is not None else {"resources": {}}
        return routine_run.run_routine(
            runtime=self.runtime, store=self.store, service_factory=self.service,
            host_config=config, revision=REV, keepset_env=self.env, **overrides)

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

    def test_a_run_killed_while_measuring_has_its_outcome_and_retention_recorded(self):
        seen = []

        def killed(*_args, **_kwargs):
            seen.append(self.store.runs()[0])
            raise SystemExit(124)

        with patch.object(keepset, "attribution", side_effect=killed), \
                patch.object(routine_run, "_job_retention_pass", return_value={"status": "done"}):
            with self.assertRaises(SystemExit):
                self.run_once()
        self.assertEqual((seen[0]["outcome"], seen[0]["job_retention"]), ("reclaimed", {"status": "done"}))
        self.assertIsNotNone(seen[0]["ended_at"])
        self.assertEqual(self.store.runs()[0]["outcome"], "reclaimed")

    def test_no_time_left_measures_nothing_and_keeps_the_outcome(self):
        spent = [0.0]

        def spend(*_args, **_kwargs):
            spent[0] = 30 * 60
            return {"status": "done"}

        with patch.object(routine_run, "_job_retention_pass", side_effect=spend), \
                patch.object(keepset, "attribution", side_effect=AssertionError("no time left")):
            record = self.run_once(monotonic=lambda: time.monotonic() + spent[0])["run"]
        self.assertEqual(record["outcome"], "reclaimed")
        self.assertEqual(record["keep_set"]["attribution"], {"error": "run_bound_exceeded"})
        self.assertEqual(self.store.runs()[0]["keep_set"]["attribution"], {"error": "run_bound_exceeded"})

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


PROJECT = "sandbox-clean-workspace-1"
CID = "a" * 64
NID = "b" * 64
DB = PROJECT + "_db"


class EngineStack:
    """``docker`` answers for one workspace stack, enforced by the real teardown."""

    def __init__(self, containers, volumes, networks):
        self.members = {"containers": containers, "volumes": volumes, "networks": networks}
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        args = argv[1:]
        if args[:3] in (["ps", "-a", "--format"], ["volume", "ls", "--format"]):
            return 0, PROJECT + "\n", ""
        if args[:2] == ["ps", "-aq"] and args[-1].startswith("label="):
            return 0, "".join(c + "\n" for c in self.members["containers"]), ""
        if args[:2] == ["ps", "-aq"]:
            return 0, "", ""
        if args[:3] == ["volume", "ls", "-q"]:
            return 0, "".join(v + "\n" for v in self.members["volumes"]), ""
        if args[:3] == ["network", "ls", "-q"]:
            return 0, "".join(n + "\n" for n in self.members["networks"]), ""
        return 0, "", ""

    def mutations(self):
        return [call for call in self.calls
                if call[1:3] in (["rm", "-f"], ["stop", "-t"], ["volume", "rm"], ["network", "rm"])]


class Purpose(KeepSetCase):
    """Finding 1: keep-set and preview plans never run through ordinary cleanup."""

    def policy(self):
        return kp.parse_policy({"resources": {"cleanup_policy": POLICY}})

    def plan_files(self):
        root = self.home / "plans"
        return sorted(root.glob("*.json")) if root.exists() else []

    def test_preview_saves_no_plan(self):
        keepset.preview(self.service(), self.env,
                        host_config={"resources": {"cleanup_policy": POLICY}})
        self.assertEqual(self.plan_files(), [])

    def test_ordinary_cleanup_refuses_a_keepset_plan(self):
        result = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        plan_id = result.probe_data["plan_id"]
        self.assertTrue(plan_id)
        for kwargs in ({}, {"tier": "safe"}, {"revalidate": lambda item: None},
                       {"execution_purpose": "keep_set"}):
            payload = self.service().cleanup(plan_id=plan_id, confirm=True, **kwargs)
            self.assertEqual(payload["status"], "refused", kwargs)
            self.assertEqual(payload["error"]["code"], "plan_purpose_mismatch", kwargs)
        self.assertEqual(self.host.reclaimed, [])

    def test_keepset_path_refuses_an_ordinary_plan(self):
        planned = self.service().plan("safe")
        self.assertTrue(planned["ok"], planned)
        payload = self.service().cleanup(plan_id=planned["data"]["plan_id"], confirm=True,
                                         revalidate=lambda item: None,
                                         execution_purpose="keep_set")
        self.assertEqual(payload["error"]["code"], "plan_purpose_mismatch")
        self.assertEqual(self.host.reclaimed, [])

    def test_missing_safety_evidence_saves_no_plan(self):
        shutil.rmtree(self.proc)
        result = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        self.assertIn("process_table", result.missing)
        self.assertIsNone(result.probe_data["plan_id"])
        self.assertFalse(result.probe_data["persisted"])
        self.assertEqual(self.plan_files(), [])


class Stack(KeepSetCase):
    """Finding 2: every stack member is listed, approved and enforced."""

    def setUp(self):
        super().setUp()
        labels = {"com.docker.compose.project": PROJECT}
        self.runner.stacks[PROJECT] = {
            "containers": [{"Id": CID, "Name": "/clean-wp", "State": {"Running": False},
                            "Config": {"Labels": labels}}],
            "volumes": [{"Name": DB, "Labels": labels}],
            "networks": [{"Id": NID, "Name": PROJECT + "_default", "Containers": {CID: {}}}],
        }
        self.config = {"resources": {"cleanup_policy": POLICY}}
        self.workspace = f"worktree:{self.deploy / 'clean-workspace-1'}"
        self.members = [f"container:{CID}", f"stack_volume:{DB}", f"network:{NID}"]

    def test_preview_lists_each_member(self):
        plan_id = keepset.preview(self.service(), self.env, host_config=self.config)["plan_id"]
        rows = {row["identity"]: row for row in keepset.read_preview(self.env, plan_id)["items"]}
        self.assertEqual(rows[self.workspace]["stack"], self.members)
        for member in self.members:
            self.assertEqual(rows[member]["workspace"], self.workspace)

    def test_partial_approval_skips_the_workspace(self):
        plan_id = keepset.preview(self.service(), self.env, host_config=self.config)["plan_id"]
        report = keepset.apply_approved(self.service(), self.env, host_config=self.config,
                                        plan_id=plan_id,
                                        approved=[self.workspace, f"container:{CID}"])
        self.assertEqual(report["skipped_reasons"].get("incompletely_approved"), 1)
        self.assertEqual(self.host.reclaimed, [])

    def test_member_added_after_preview_needs_approval(self):
        plan_id = keepset.preview(self.service(), self.env, host_config=self.config)["plan_id"]
        self.runner.stacks[PROJECT]["volumes"].append({"Name": PROJECT + "_new", "Labels": {}})
        report = keepset.apply_approved(self.service(), self.env, host_config=self.config,
                                        plan_id=plan_id, approved=[self.workspace, *self.members])
        self.assertEqual(report["skipped_reasons"].get("incompletely_approved"), 1)
        self.assertEqual(self.host.reclaimed, [])

    def test_full_approval_sends_the_exact_scope_and_the_teardown_enforces_it(self):
        plan_id = keepset.preview(self.service(), self.env, host_config=self.config)["plan_id"]
        keepset.apply_approved(self.service(), self.env, host_config=self.config,
                               plan_id=plan_id, approved=[self.workspace, *self.members])
        self.assertEqual(len(self.host.reclaimed), 1)
        scope = self.host.reclaimed[0]["teardown_scope"]
        self.assertEqual(scope, {"containers": [CID], "volumes": [DB], "networks": [NID]})
        # The shipped teardown refuses before any mutation when the engine
        # holds a member outside that scope.
        for extra in ({"containers": [CID, "f" * 64]}, {"volumes": [DB, PROJECT + "_x"]},
                      {"networks": [NID, "e" * 64]}):
            members = {"containers": [CID], "volumes": [DB], "networks": [NID], **extra}
            engine = EngineStack(**members)
            outcome = teardown_workspace_stack(engine, "clean-workspace-1", [], scope=scope)
            self.assertFalse(outcome["ok"])
            self.assertTrue(outcome["failures"][0].startswith("unapproved_stack_member:"), outcome)
            self.assertEqual(engine.mutations(), [])
        engine = EngineStack([CID], [DB], [NID])
        outcome = teardown_workspace_stack(engine, "clean-workspace-1", [], scope=scope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual((outcome["containers_removed"], outcome["volumes_removed"],
                          outcome["networks_removed"]), (1, [DB], [NID]))

    def test_routine_run_sends_the_scope_it_checked(self):
        self.run_once()
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(self.host.reclaimed[0]["teardown_scope"],
                         {"containers": [CID], "volumes": [DB], "networks": [NID]})

    def test_shared_or_pinned_member_keeps_the_workspace(self):
        cases = {
            "stack_volume_shared": lambda: self.runner.volume_users.update({DB: [CID, "9" * 64]}),
            "stack_network_shared": lambda: self.runner.stacks[PROJECT]["networks"][0][
                "Containers"].update({"9" * 64: {}}),
            "stack_pinned": lambda: ev.write_pins(self.env.store_root, {"clean-wp": {"pinned_at": "t"}}),
        }
        for reason, arrange in cases.items():
            with self.subTest(reason):
                saved = json.dumps(self.runner.stacks)
                arrange()
                preview = keepset.preview(self.service(), self.env, host_config=self.config)
                identities = {row["identity"] for row in keepset.read_preview(
                    self.env, preview["plan_id"])["items"]}
                self.assertNotIn(self.workspace, identities)
                self.assertIn({"identity": self.workspace, "reason": reason},
                              preview["summary"]["workspaces_kept"])
                self.host.reclaimed.clear()
                self.run_once()
                self.assertEqual(self.host.reclaimed, [])
                self.runner.stacks = json.loads(saved)
                self.runner.volume_users.clear()
                ev.write_pins(self.env.store_root, {})


class Untracked(KeepSetCase):
    """Finding 3: untracked files keep a workspace, finished-job ones included."""

    def add_finished_job(self):
        path = self.deploy / "job-workspace-4"
        (path / ".git").mkdir(parents=True)
        os.utime(path, (self.old, self.old))
        self.block["entries"].append({
            "name": path.name, "path": str(path), "size_bytes": 64, "size_state": "measured",
            "mtime": self.old, "is_workspace": True, "is_symlink": False, "registry": False,
            "active_job": False, "indexed": False, "hosted": False, "protections": [],
            "finished_job_idle": True, "containers": []})

    def test_untracked_file_keeps_a_finished_job_workspace(self):
        self.add_finished_job()
        self.runner.untracked.add("job-workspace-4")
        record = self.run_once()["run"]
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertEqual(record["keep_set"]["checkouts"]["kept_by_reason"]["uncommitted"]["count"], 2)
        status = [call for call in self.runner.calls if call[0] == "git" and "status" in call]
        self.assertTrue(status)
        self.assertTrue(all("-uno" not in call and "--untracked-files=normal" in call
                            for call in status))

    def test_untracked_file_added_after_planning_keeps_the_workspace(self):
        original = keepset.execute

        def write_then_execute(*args, **kwargs):
            self.runner.untracked.add("clean-workspace-1")
            return original(*args, **kwargs)

        with patch.object(keepset, "execute", side_effect=write_then_execute):
            record = self.run_once()["run"]
        self.assertEqual(self.host.reclaimed, [])
        self.assertEqual(record["skipped_reasons"].get("uncommitted"), 1)


class PerItem(KeepSetCase):
    """Finding 5: each item is revalidated and submitted on its own."""

    def setUp(self):
        super().setUp()
        path = self.deploy / "clean-workspace-5"
        (path / ".git").mkdir(parents=True)
        os.utime(path, (self.old, self.old))
        self.block["entries"].append({
            "name": path.name, "path": str(path), "size_bytes": 32, "size_state": "measured",
            "mtime": self.old, "is_workspace": True, "is_symlink": False, "containers": [],
            "registry": False, "active_job": False, "indexed": False, "hosted": False,
            "protections": []})

    def test_each_item_is_submitted_alone(self):
        self.run_once()
        self.assertEqual(len(self.host.batches), 2)
        self.assertTrue(all(len(batch) == 1 for batch in self.host.batches))

    def test_pin_added_between_items_keeps_the_second(self):
        def pin_the_other(count):
            first = Path(self.host.batches[0][0]).name
            other = "clean-workspace-5" if first == "clean-workspace-1" else "clean-workspace-1"
            ev.write_pins(self.env.store_root, {other: {"pinned_at": "t"}})

        self.host.after_batch = pin_the_other
        record = self.run_once()["run"]
        self.assertEqual(len(self.host.batches), 1)
        self.assertEqual(record["skipped_reasons"].get("pinned"), 1)

    def test_process_scan_lost_mid_run_stops_as_partial(self):
        self.host.after_batch = lambda count: shutil.rmtree(self.proc)
        record = self.run_once()["run"]
        self.assertEqual(len(self.host.batches), 1)
        self.assertEqual((record["outcome"], record["reason"]), ("reclaimed", "partial"))
        self.assertEqual(record["keep_set"]["applied"]["stopped"], "process_table")
        self.assertEqual(record["skipped_reasons"].get("stopped_process_table"), 1)
        outcomes = record["keep_set"]["applied"]
        self.assertEqual(outcomes["probe_status"], "partial")
        self.assertTrue((self.tmp / "old-build").exists())


if __name__ == "__main__":
    unittest.main()
