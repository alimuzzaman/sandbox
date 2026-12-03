"""Spec 090 host-local executor: per-item revalidation, manifest, no force."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from sandbox.resources.keepset import apply as ap
from sandbox.resources.keepset.policy import KeepSetItem, evidence_digest, parse_policy
from sandbox.resources.reclaim_service import EvidenceLost

NOW = 2_000_000_000.0
OLD = NOW - 3 * 86400
ANON = "b" * 64
POLICY = parse_policy({"resources": {"cleanup_policy": {
    "mode": "keep_set", "dedicated": True, "build_cache_cap": "1GB",
    "cotenants": [{"name": "miu", "tmp_globs": ["miu-*"], "volume_globs": ["miu_*"]}]}}})


class FakeDocker:
    def __init__(self, *, volume_users="", volume_labels=None, removal=(0, "", ""), engine_up=True,
                 cache="5GB"):
        self.volume_users, self.removal, self.engine_up, self.cache = volume_users, removal, engine_up, cache
        self.volume_labels = {"com.docker.volume.anonymous": ""} if volume_labels is None else volume_labels
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if not self.engine_up:
            return 1, "", "Cannot connect to the Docker daemon"
        if argv[:3] == ["docker", "volume", "inspect"]:
            return 0, json.dumps([{"Name": argv[3], "Labels": self.volume_labels,
                                   "CreatedAt": "2033-05-15T00:00:00Z"}]), ""
        if argv[:3] == ["docker", "ps", "-aq"]:
            return 0, self.volume_users, ""
        if argv[:2] == ["sudo", "-n"]:
            return 0, f"{OLD:.0f}\n", ""
        if argv[:3] == ["docker", "image", "inspect"]:
            return 0, json.dumps([{"Id": "sha256:i1", "Created": "2033-05-15T00:00:00Z",
                                   "RepoTags": [argv[3]]}]), ""
        if argv[:3] == ["docker", "system", "df"]:
            return 0, json.dumps({"Type": "Build Cache", "Size": self.cache}), ""
        if argv[1:3] in (["volume", "rm"], ["image", "rm"], ["buildx", "prune"], ["builder", "prune"]):
            return self.removal
        raise AssertionError(argv)


def volume_item(name=ANON, digest=None):
    from sandbox.resources.keepset.evidence import _epoch
    created = _epoch("2033-05-15T00:00:00Z")
    labels = {"com.docker.volume.anonymous": ""}
    return KeepSetItem("volume", name, "sandbox", "dedicated_host", "remove", "idle_anonymous_volume",
                       bytes=100, digest=digest or evidence_digest(created, sorted(labels.items())))


class Harness(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.manifest = self.dir / "deletions" / "run.jsonl"
        self.manifest.parent.mkdir()
        self.pins = {}
        self.busy = frozenset()
        self.lost = None
        self.now = NOW

    def revalidator(self, run, policy=POLICY, tmp_root=None):
        return ap.Revalidator(policy=policy, run=run, now=lambda: self.now, pins=lambda: self.pins,
                              busy_paths=lambda: self.busy, safety=lambda: self.lost,
                              tmp_root=str(tmp_root or self.dir))

    def apply(self, items, run, policy=POLICY, tmp_root=None):
        return ap.apply_items(items, run_id="r1", manifest=self.manifest,
                              revalidate=self.revalidator(run, policy, tmp_root), run=run,
                              policy=policy, deadline=time.monotonic() + 60)

    def records(self):
        return [json.loads(line) for line in self.manifest.read_text().splitlines()]


class Volumes(Harness):
    def test_idle_anonymous_volume_is_removed_without_force(self):
        docker = FakeDocker()
        result = self.apply([volume_item()], docker)
        self.assertEqual(result["outcomes"][0]["status"], "removed")
        self.assertIn(["docker", "volume", "rm", ANON], docker.calls)
        self.assertFalse(any("-f" in c or "--force" in c for c in docker.calls if c[1] == "volume"))
        phases = [(r["phase"], r.get("status")) for r in self.records()]
        self.assertEqual(phases, [("intent", None), ("outcome", "removed")])
        self.assertEqual(self.records()[0]["seq"], ap.SEQ_BASE)

    def test_in_use_changed_pinned_and_cotenant_are_skipped(self):
        recent = FakeDocker()
        self.now = NOW - 2 * 86400 - 3 * 3600  # one day after creation, inside the window
        self.assertEqual(self.apply([volume_item()], recent)["outcomes"][0]["reason"], "recent")
        self.now = NOW
        cases = [
            (FakeDocker(volume_users="c9\n"), volume_item(), "container_use"),
            (FakeDocker(), volume_item(digest="other"), "changed"),
            (FakeDocker(), volume_item(name="miu_data"), "cotenant"),
        ]
        for docker, item, reason in cases:
            with self.subTest(reason=reason):
                result = self.apply([item], docker)
                self.assertEqual(result["outcomes"][0]["reason"], reason)
                self.assertFalse(any(c[1:3] == ["volume", "rm"] for c in docker.calls))
        self.pins = {"volume:" + ANON: {}}
        self.assertEqual(self.apply([volume_item()], FakeDocker())["outcomes"][0]["reason"], "pinned")

    def test_dedicated_rule_needs_readable_declarations(self):
        policy = parse_policy({"resources": {"cleanup_policy": {"mode": "keep_set", "dedicated": True,
                                                                 "cotenants": "broken"}}})
        docker = FakeDocker()
        self.assertEqual(self.apply([volume_item()], docker, policy)["outcomes"][0]["reason"],
                         "unknown_ownership")
        self.assertFalse(any(c[1:3] == ["volume", "rm"] for c in docker.calls))

    def test_engine_loss_stops_the_run_as_partial(self):
        result = self.apply([volume_item(), volume_item(name="c" * 64)], FakeDocker(engine_up=False))
        self.assertEqual(result["stopped"], "container_engine")
        self.assertEqual(result["outcomes"], [])
        self.assertFalse(self.manifest.exists())

    def test_safety_evidence_loss_stops_before_the_next_item(self):
        self.lost = "process_table"
        self.assertEqual(self.apply([volume_item()], FakeDocker())["stopped"], "process_table")
        with self.assertRaises(EvidenceLost):
            self.revalidator(FakeDocker())(volume_item())

    def test_engine_refusal_is_reported_not_forced(self):
        docker = FakeDocker(removal=(1, "", "Error: volume is in use - [c1]"))
        outcome = self.apply([volume_item()], docker)["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "container_use"))
        self.assertEqual(self.records()[-1]["verified_absent"], False)


class BuildCache(Harness):
    item = KeepSetItem("build_cache", "build_cache", "sandbox", "dedicated_host", "remove",
                       "build_cache_above_cap", bytes=4_000_000_000)

    def test_prune_to_cap_with_builder_fallback(self):
        docker = FakeDocker(removal=(1, "", "unknown flag: --max-used-space"))
        self.apply([self.item], docker)
        prunes = [c for c in docker.calls if "prune" in c]
        self.assertEqual(prunes[0], ["docker", "buildx", "prune", "-f", "--max-used-space", "1000000000b"])
        self.assertEqual(prunes[1], ["docker", "builder", "prune", "-f", "--keep-storage", "1000000000b"])
        self.assertFalse(any("--all" in c or "-a" in c for c in prunes))

    def test_within_cap_is_skipped(self):
        docker = FakeDocker(cache="900MB")
        self.assertEqual(self.apply([self.item], docker)["outcomes"][0]["reason"], "within_cap")
        self.assertFalse(any("prune" in c for c in docker.calls))


class Tmp(Harness):
    def make(self, name, age=OLD):
        path = self.dir / name
        path.mkdir()
        (path / "f").write_text("x")
        os.utime(path / "f", (age, age))
        os.utime(path, (age, age))
        info = path.lstat()
        return KeepSetItem("tmp", str(path), "sandbox", "dedicated_host", "remove", "idle_tmp",
                           bytes=1, digest=evidence_digest(info.st_ino, age, info.st_uid))

    def test_idle_owned_child_is_removed(self):
        item = self.make("build-1")
        self.assertEqual(self.apply([item], FakeDocker())["outcomes"][0]["status"], "removed")
        self.assertFalse(Path(item.locator).exists())

    def test_busy_recent_cotenant_symlink_and_nested_are_kept(self):
        busy = self.make("busy")
        self.busy = frozenset({busy.locator})
        recent = self.make("recent", age=NOW - 60)
        cotenant = self.make("miu-run")
        link = self.dir / "link"
        os.symlink(self.dir / "busy", link)
        nested = KeepSetItem("tmp", str(self.dir / "busy" / "f"), "sandbox", "dedicated_host",
                             "remove", "idle_tmp")
        symlink = KeepSetItem("tmp", str(link), "sandbox", "dedicated_host", "remove", "idle_tmp")
        result = self.apply([busy, recent, cotenant, symlink, nested], FakeDocker())
        reasons = [o["reason"] for o in result["outcomes"]]
        self.assertEqual(reasons, ["in_use", "recent", "cotenant", "symlink", "not_direct_tmp_child"])
        for path in (busy.locator, recent.locator, cotenant.locator, str(link)):
            self.assertTrue(os.path.lexists(path))

    def test_changed_since_plan_is_kept(self):
        item = self.make("moved")
        os.utime(Path(item.locator) / "f", (OLD + 10, OLD + 10))
        self.assertEqual(self.apply([item], FakeDocker())["outcomes"][0]["reason"], "changed")


class HostedSource(Harness):
    def setUp(self):
        super().setUp()
        self.home = self.dir / "home"
        self.root = self.home / "deploy-src" / "hosts"

    def make(self, name="old", age=OLD):
        path = self.root / name
        (path / "wp").mkdir(parents=True)
        (path / "wp" / "f").write_text("x")
        for target in (path / "wp" / "f", path / "wp", path):
            os.utime(target, (age, age))
        info = path.lstat()
        return KeepSetItem("hosted_source", str(path), "sandbox", "sandbox_root", "remove",
                           "hosted_source_orphan", bytes=4096,
                           digest=evidence_digest(info.st_ino, age, info.st_uid), category="deployment_sources")

    def apply(self, items, run, policy=POLICY, tmp_root=None, home="default"):
        home = self.home if home == "default" else home
        revalidate = ap.Revalidator(policy=policy, run=run, now=lambda: self.now, pins=lambda: self.pins,
                                    busy_paths=lambda: self.busy, safety=lambda: self.lost,
                                    tmp_root=str(self.dir), sandbox_home=home)
        return ap.apply_items(items, run_id="r1", manifest=self.manifest, revalidate=revalidate, run=run,
                              policy=policy, deadline=time.monotonic() + 60, sandbox_home=home)

    def test_an_orphan_is_removed_under_its_source_lock_with_intent_first(self):
        item = self.make()
        result = self.apply([item], FakeDocker())
        self.assertEqual(result["outcomes"][0]["status"], "removed")
        self.assertFalse(Path(item.locator).exists())
        self.assertTrue((self.home / ".sandbox" / "host-source-old.lock").exists())
        phases = [(r["phase"], r.get("status"), r["kind"]) for r in self.records()]
        self.assertEqual(phases, [("intent", None, "hosted_source"), ("outcome", "removed", "hosted_source")])

    def test_a_held_source_lock_or_a_new_lease_keeps_the_source(self):
        import fcntl

        item = self.make()
        guard = self.home / ".sandbox"
        guard.mkdir()
        with open(guard / "host-source-old.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            outcome = self.apply([item], FakeDocker())["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "source_lock_busy"))
        self.assertTrue(Path(item.locator).exists())
        (guard / "host-apply-old-sandbox.lease").write_text("")
        self.assertEqual(ap._remove_hosted_source(item, run=FakeDocker(), sandbox_home=self.home),
                         ("skipped", "active_apply"))
        self.assertEqual(self.apply([item], FakeDocker())["outcomes"][0]["reason"], "active_apply")
        self.assertTrue(Path(item.locator).exists())

    def test_fresh_evidence_keeps_a_referenced_busy_or_changed_source(self):
        live = self.make("live")
        (self.home / "runtime" / "hosts" / "live").mkdir(parents=True)
        busy = self.make("busy")
        self.busy = frozenset({busy.locator})
        changed = self.make("changed")
        os.utime(Path(changed.locator) / "wp" / "f", (OLD + 10, OLD + 10))
        recent = self.make("recent", age=NOW - 60)
        self.pins = {"hosted_source:" + str(self.root / "pinned"): {}}
        pinned = self.make("pinned")
        nested = KeepSetItem("hosted_source", str(self.root / "busy" / "wp"), "sandbox", "sandbox_root",
                             "remove", "hosted_source_orphan")
        result = self.apply([live, busy, changed, recent, pinned, nested], FakeDocker())
        self.assertEqual([o["reason"] for o in result["outcomes"]],
                         ["hosted_runtime", "in_use", "changed", "recent", "pinned", "not_direct_hosts_child"])
        for item in (live, busy, changed, recent, pinned):
            self.assertTrue(Path(item.locator).exists())

    def test_lost_records_or_engine_stop_the_run(self):
        item = self.make()
        stacks = self.home / "runtime" / "stacks"
        stacks.mkdir(parents=True)
        (stacks / "registry.json").write_text("{")
        self.assertEqual(self.apply([item], FakeDocker())["stopped"], "hosted_site_registry")
        (stacks / "registry.json").unlink()
        self.assertEqual(self.apply([item], FakeDocker(engine_up=False))["stopped"], "container_engine")
        self.assertTrue(Path(item.locator).exists())
        self.assertEqual(self.apply([item], FakeDocker(), home=None)["outcomes"][0]["reason"],
                         "unsupported_resource_kind")


if __name__ == "__main__":
    unittest.main()
