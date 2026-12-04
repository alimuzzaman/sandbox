"""Spec 090 host-local executor: per-item revalidation, manifest, no force."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
import unittest.mock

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
                 cache="5GB", mounts=(0, "/\n", "")):
        self.volume_users, self.removal, self.engine_up, self.cache = volume_users, removal, engine_up, cache
        self.mounts = mounts
        self.volume_labels = {"com.docker.volume.anonymous": ""} if volume_labels is None else volume_labels
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[0] == "findmnt":
            return self.mounts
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
        # Every planned item is kept as stopped_<evidence>, never a failure.
        self.assertEqual([(o["status"], o["reason"]) for o in result["outcomes"]],
                         [("skipped", "stopped_container_engine")] * 2)
        self.assertEqual([r["phase"] for r in self.records()], ["outcome", "outcome"])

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


class Images(Harness):
    def item(self, tag="app:old"):
        from sandbox.resources.keepset.evidence import _epoch
        return KeepSetItem("image", tag, "sandbox", "dedicated_host", "remove", "unused_image_tag",
                           bytes=10, digest=evidence_digest("sha256:i1", _epoch("2033-05-15T00:00:00Z")),
                           extra={"image_id": "sha256:i1"})

    def apply_with_refs(self, refs):
        revalidate = ap.Revalidator(policy=POLICY, run=FakeDocker(), now=lambda: self.now,
                                    pins=lambda: self.pins, busy_paths=lambda: self.busy,
                                    safety=lambda: self.lost, image_refs=refs)
        run = FakeDocker()
        return ap.apply_items([self.item()], run_id="r1", manifest=self.manifest, revalidate=revalidate,
                              run=run, policy=POLICY, deadline=time.monotonic() + 60), run

    def test_a_site_registered_since_the_plan_keeps_its_image(self):
        # A containerless hosted site that now names the tag in its Compose file.
        reads = []

        def refs():
            reads.append(1)
            return frozenset({"app:old"}), True

        result, run = self.apply_with_refs(refs)
        self.assertEqual(result["outcomes"][0]["reason"], "hosted_site_image")
        self.assertEqual(reads, [1])
        self.assertFalse(any(call[1:3] == ["image", "rm"] for call in run.calls))
        result, _run = self.apply_with_refs(lambda: (frozenset({"app"}), True))
        self.assertEqual(result["outcomes"][0]["reason"], "hosted_site_image")

    def test_unreadable_site_configuration_stops_the_run(self):
        result, run = self.apply_with_refs(lambda: (frozenset(), False))
        self.assertEqual(result["stopped"], "hosted_site_configuration")
        self.assertEqual([(o["status"], o["reason"]) for o in result["outcomes"]],
                         [("skipped", "stopped_hosted_site_configuration")])
        self.assertFalse(any(call[1:3] == ["image", "rm"] for call in run.calls))

    def test_an_unclaimed_tag_is_removed(self):
        result, run = self.apply_with_refs(lambda: (frozenset({"other:1"}), True))
        self.assertEqual(result["outcomes"][0]["status"], "removed")
        self.assertIn(["docker", "image", "rm", "app:old"], run.calls)


class FreshEvidence(Harness):
    def test_process_or_pin_evidence_lost_before_an_item_stops_without_a_failure(self):
        def lost_processes():
            raise EvidenceLost("process_table")

        def lost_pins():
            raise EvidenceLost("pins")

        for kwargs, expected in (({"busy_paths": lost_processes}, "process_table"),
                                 ({"pins": lost_pins}, "pins")):
            options = {"pins": lambda: self.pins, "busy_paths": lambda: self.busy, **kwargs}
            revalidate = ap.Revalidator(policy=POLICY, run=FakeDocker(), now=lambda: self.now,
                                        safety=lambda: None, tmp_root=str(self.dir), **options)
            path = self.dir / "old"
            path.mkdir(exist_ok=True)
            os.utime(path, (OLD, OLD))
            info = path.lstat()
            item = KeepSetItem("tmp", str(path), "sandbox", "dedicated_host", "remove", "idle_tmp",
                               digest=evidence_digest(info.st_ino, OLD, info.st_uid))
            result = ap.apply_items([item], run_id="r1", manifest=self.manifest, revalidate=revalidate,
                                    run=FakeDocker(), policy=POLICY, deadline=time.monotonic() + 60)
            self.assertEqual(result["stopped"], expected)
            self.assertEqual([(o["status"], o["reason"]) for o in result["outcomes"]],
                             [("skipped", "stopped_" + expected)])
            self.assertTrue(path.exists())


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
                           bytes=1, digest=evidence_digest(info.st_ino, age, info.st_uid),
                           extra={"device": info.st_dev, "inode": info.st_ino})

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

    def test_a_symlinked_deploy_src_or_hosts_parent_keeps_the_target(self):
        victim = self.dir / "elsewhere" / "old"
        (victim / "wp").mkdir(parents=True)
        (victim / "wp" / "f").write_text("x")
        for target in (victim / "wp" / "f", victim / "wp", victim):
            os.utime(target, (OLD, OLD))
        info = victim.lstat()
        self.home.mkdir()
        (self.home / "deploy-src").mkdir()
        os.symlink(self.dir / "elsewhere", self.root)
        item = KeepSetItem("hosted_source", str(self.root / "old"), "sandbox", "sandbox_root", "remove",
                           "hosted_source_orphan", digest=evidence_digest(info.st_ino, OLD, info.st_uid))
        outcome = self.apply([item], FakeDocker())["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "unsafe_path"))
        self.assertTrue((victim / "wp" / "f").exists())
        self.assertEqual(ap._remove_hosted_source(item, run=FakeDocker(), sandbox_home=self.home),
                         ("skipped", "unsafe_path"))
        self.assertTrue((victim / "wp" / "f").exists())

    def test_a_mount_inside_the_source_keeps_it(self):
        item = self.make()
        mounted = FakeDocker(mounts=(0, f"/\n{item.locator}/wp\n", ""))
        outcome = self.apply([item], mounted)["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "mount"))
        self.assertEqual(ap._remove_hosted_source(item, run=mounted, sandbox_home=self.home),
                         ("skipped", "mount"))
        # An unreadable mount table under the source lock stops the run.
        with self.assertRaises(EvidenceLost):
            ap._remove_hosted_source(item, run=FakeDocker(mounts=(1, "", "")), sandbox_home=self.home)
        self.assertEqual(self.apply([item], FakeDocker(mounts=(1, "", "")))["stopped"], "mount_table")
        self.assertTrue(Path(item.locator, "wp", "f").exists())

    def test_references_are_checked_again_under_the_source_lock(self):
        # A record that appears after the pre-check, while the lock is being
        # taken, still keeps the source: every check repeats under the lock.
        item = self.make()
        checks = []

        def recheck(current):
            checks.append(current.identity)
            (self.home / "runtime" / "hosts" / "old").mkdir(parents=True, exist_ok=True)
            return ap.Revalidator(policy=POLICY, run=FakeDocker(), now=lambda: self.now,
                                  pins=lambda: self.pins, busy_paths=lambda: self.busy,
                                  safety=lambda: None, tmp_root=str(self.dir),
                                  sandbox_home=self.home)(current)

        self.assertEqual(ap._remove_hosted_source(item, run=FakeDocker(), sandbox_home=self.home,
                                                  recheck=recheck), ("skipped", "hosted_runtime"))
        self.assertEqual(checks, [item.identity])
        self.assertTrue(Path(item.locator, "wp", "f").exists())

        def lost(_current):
            raise EvidenceLost("hosted_site_registry")

        with self.assertRaises(EvidenceLost):
            ap._remove_hosted_source(item, run=FakeDocker(), sandbox_home=self.home, recheck=lost)
        self.assertTrue(Path(item.locator, "wp", "f").exists())

    def test_removal_never_enters_another_device(self):
        # A mount that appears after the mount-table check: the child
        # directory's device differs from the source's, so the walk refuses it.
        item = self.make()
        real_stat = os.stat

        def other_device(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == "wp" and kwargs.get("dir_fd") is not None:
                return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1) + tuple(info)[3:])
            return info

        with unittest.mock.patch("os.stat", other_device):
            status = ap._remove_hosted_source(item, run=FakeDocker(), sandbox_home=self.home)
        self.assertEqual(status, ("failed", "mount_inside_source"))
        self.assertTrue(Path(item.locator, "wp", "f").exists())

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
