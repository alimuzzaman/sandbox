"""Spec 090 keep-set policy: ownership, keep reasons, cache cap, FR-012, legacy parity."""

from __future__ import annotations

import time
import unittest

from sandbox.resources import reclaim
from sandbox.resources.keepset import policy as kp

DAY = 86400
NOW = 2_000_000_000.0
ANON = "a" * 64
ANON_LABELS = {"com.docker.volume.anonymous": ""}


def host_policy(**overrides):
    raw = {"mode": "keep_set", "dedicated": True, "cotenants": [
        {"name": "miu", "tmp_globs": ["miu-*"], "image_repos": ["catthehacker/ubuntu"],
         "docker_labels": ["miu.ci-net=1"], "volume_globs": ["act-*"]},
        {"name": "infisical", "compose_projects": ["sandbox-infisical-office"]},
    ]}
    raw.update(overrides)
    return kp.parse_policy({"resources": {"cleanup_policy": raw}})


class ParsePolicy(unittest.TestCase):
    def test_absent_policy_is_legacy(self):
        parsed = kp.parse_policy({})
        self.assertEqual(parsed.mode, "legacy")
        self.assertFalse(parsed.keep_set)
        self.assertEqual(parsed.idle_window_seconds, DAY)
        self.assertEqual(parsed.build_cache_cap_bytes, 10 * 10**9)

    def test_values_and_errors(self):
        parsed = host_policy(idle_window="12h", build_cache_cap="5GB")
        self.assertTrue(parsed.valid and parsed.keep_set and parsed.dedicated_ownership)
        self.assertEqual((parsed.idle_window_seconds, parsed.build_cache_cap_bytes),
                         (12 * 3600, 5 * 10**9))
        bad = kp.parse_policy({"resources": {"cleanup_policy": {"mode": "purge"}}})
        self.assertEqual(bad.mode, "invalid")
        self.assertFalse(bad.valid)

    def test_missing_or_malformed_declarations_disable_dedicated_rule(self):
        for cotenants in (None, "miu", [{"name": "miu", "tmp_globs": 3}], [{"name": "x", "bogus": []}]):
            parsed = host_policy(cotenants=cotenants)
            self.assertTrue(parsed.valid, cotenants)
            self.assertTrue(parsed.dedicated)
            self.assertFalse(parsed.dedicated_ownership, cotenants)


class Ownership(unittest.TestCase):
    def test_docker_anonymous_label_does_not_block_dedicated_ownership(self):
        policy = host_policy()
        owner, basis, _ = kp.volume_ownership({"name": ANON, "labels": ANON_LABELS}, policy)
        self.assertEqual((owner, basis), ("sandbox", "dedicated_host"))
        owner, basis, _ = kp.volume_ownership(
            {"name": ANON, "labels": {**ANON_LABELS, "com.example.app": "x"}}, policy)
        self.assertEqual((owner, basis), ("unknown", "foreign_labels"))

    def test_unlabelled_named_volume_is_unknown(self):
        owner, basis, _ = kp.volume_ownership({"name": "xs-rexenv-qamod-work", "labels": {}}, host_policy())
        self.assertEqual((owner, basis), ("unknown", "unlabelled_named_volume"))

    def test_cotenant_and_sandbox_label(self):
        policy = host_policy()
        self.assertEqual(kp.volume_ownership({"name": "act-cache", "labels": {}}, policy)[0], "cotenant")
        labelled = {"name": "v", "labels": {"com.docker.compose.project": "sandbox-x-workspace-1"}}
        self.assertEqual(kp.volume_ownership(labelled, policy)[:2], ("sandbox", "sandbox_label"))

    def test_declarations_unavailable_keeps_anonymous_items_unknown(self):
        policy = host_policy(cotenants=None)
        owner, basis, _ = kp.volume_ownership({"name": ANON, "labels": ANON_LABELS}, policy)
        self.assertEqual((owner, basis), ("unknown", "declarations_unavailable"))
        owner, basis, _ = kp.tmp_ownership({"name": "tmp.x", "path": "/tmp/tmp.x"}, policy)
        self.assertEqual((owner, basis), ("unknown", "declarations_unavailable"))


class Selection(unittest.TestCase):
    def setUp(self):
        self.policy = host_policy()
        self.old = NOW - 3 * DAY

    def volume(self, name, labels=None, **extra):
        return {"name": name, "labels": labels if labels is not None else ANON_LABELS,
                "created_at": self.old, "size_bytes": 10, **extra}

    def decisions(self, items):
        return {item.locator: (item.decision, item.reason) for item in items}

    def test_volume_keep_reasons(self):
        volumes = [
            self.volume(ANON),
            self.volume("b" * 64, created_at=NOW - 3600),
            self.volume("c" * 64, data_mtime=NOW - 3600),
            self.volume("d" * 64),
            self.volume("e" * 64),
            self.volume("named-data", labels={}),
            self.volume("sandbox-host-site_db", labels={"com.docker.compose.project": "sandbox-host-site"}),
            self.volume("sandbox-reg_db", labels={"com.docker.compose.project": "sandbox-reg"}),
            self.volume("f" * 64, labels={**ANON_LABELS, "com.docker.compose.project": "sandbox-reg"}),
        ]
        containers = [{"mounts": [{"type": "volume", "name": "d" * 64}], "running": False}]
        decided = self.decisions(kp.select_volumes(
            volumes, containers, self.policy, now=NOW, pins={"e" * 64: {}}, present_entries=()))
        self.assertEqual(decided[ANON], ("remove", "anonymous_volume_idle"))
        self.assertEqual(decided["b" * 64], ("keep", "recent"))
        self.assertEqual(decided["c" * 64], ("keep", "recent"))
        self.assertEqual(decided["d" * 64], ("keep", "container_use"))
        self.assertEqual(decided["e" * 64], ("keep", "pinned"))
        self.assertEqual(decided["named-data"], ("keep", "unknown_ownership"))
        self.assertEqual(decided["sandbox-host-site_db"], ("keep", "hosted_site"))
        self.assertEqual(decided["sandbox-reg_db"], ("keep", "sandbox_project_volume"))
        self.assertEqual(decided["f" * 64][0], "remove")

    def test_images(self):
        images = [
            {"id": "sha256:1", "repo_tags": ["sandbox-x-workspace-1-web:latest"], "created": self.old,
             "labels": {"com.docker.compose.project": "sandbox-x-workspace-1"}, "size_bytes": 900,
             "unique_bytes": 7},
            {"id": "sha256:2", "repo_tags": ["wordpress:6"], "created": self.old, "labels": {}},
            {"id": "sha256:3", "repo_tags": ["catthehacker/ubuntu:act-22.04"], "created": self.old,
             "labels": {}},
            {"id": "sha256:4", "repo_tags": ["sandbox-y-web:a", "sandbox-y-web:b"], "created": self.old,
             "labels": {"com.docker.compose.project": "sandbox-y-workspace-2"}},
            {"id": "sha256:5", "repo_tags": [], "created": self.old, "labels": {}},
            {"id": "sha256:6", "repo_tags": ["hosted/app:1"], "created": self.old,
             "labels": {"com.docker.compose.project": "sandbox-z-workspace-3"}},
        ]
        containers = [{"image_id": "sha256:4", "image_ref": "sandbox-y-web:a", "mounts": []}]
        items = kp.select_images(images, containers, self.policy, now=NOW, pins={},
                                 hosted_image_refs={"hosted/app:1"}, hosted_config_complete=True)
        decided = self.decisions(items)
        self.assertEqual(decided["sandbox-x-workspace-1-web:latest"], ("remove", "unused_image_tag"))
        self.assertEqual(next(i for i in items if i.locator.startswith("sandbox-x")).bytes, 7)
        self.assertEqual(decided["wordpress:6"], ("keep", "unknown_ownership"))
        self.assertEqual(decided["catthehacker/ubuntu:act-22.04"], ("keep", "cotenant"))
        self.assertEqual(decided["sandbox-y-web:a"], ("keep", "container_use"))
        self.assertEqual(decided["sandbox-y-web:b"], ("keep", "container_use"))
        self.assertEqual(decided["sha256:5"], ("remove", "dangling_image_idle"))
        self.assertEqual(decided["hosted/app:1"], ("keep", "hosted_site_image"))
        unreadable = kp.select_images(images[:1], [], self.policy, now=NOW, pins={},
                                      hosted_image_refs=(), hosted_config_complete=False)
        self.assertEqual(unreadable[0].reason, "hosted_configuration_unreadable")

    def test_tmp(self):
        items = [
            {"name": "tmp.old", "path": "/tmp/tmp.old", "newest_mtime": self.old, "size_bytes": 5},
            {"name": "miu-ci.1", "path": "/tmp/miu-ci.1", "newest_mtime": self.old},
            {"name": "busy", "path": "/tmp/busy", "newest_mtime": self.old},
            {"name": "fresh", "path": "/tmp/fresh", "newest_mtime": NOW - 60},
            {"name": "future", "path": "/tmp/future", "newest_mtime": NOW + 600},
            {"name": "sock", "path": "/tmp/sock", "newest_mtime": self.old, "special": True},
            {"name": "link", "path": "/tmp/link", "newest_mtime": self.old, "symlink": True},
            {"name": "tmux-1000", "path": "/tmp/tmux-1000", "newest_mtime": self.old},
            {"name": "deep", "path": "/tmp/deep", "newest_mtime": self.old, "walk_complete": False},
        ]
        decided = self.decisions(kp.select_tmp(items, self.policy, now=NOW, pins={},
                                               in_use={"/tmp/busy"}))
        self.assertEqual(decided["/tmp/tmp.old"], ("remove", "tmp_idle"))
        self.assertEqual(decided["/tmp/miu-ci.1"], ("keep", "cotenant"))
        self.assertEqual(decided["/tmp/busy"], ("keep", "in_use"))
        self.assertEqual(decided["/tmp/fresh"], ("keep", "recent"))
        self.assertEqual(decided["/tmp/future"], ("keep", "recent"))
        self.assertEqual(decided["/tmp/sock"], ("keep", "special_file"))
        self.assertEqual(decided["/tmp/link"], ("keep", "symlink"))
        self.assertEqual(decided["/tmp/tmux-1000"], ("keep", "system_or_session"))
        self.assertEqual(decided["/tmp/deep"], ("keep", "activity_unknown"))
        no_declarations = kp.select_tmp(items[:1], host_policy(cotenants=None), now=NOW, pins={},
                                        in_use=())
        self.assertEqual(no_declarations[0].decision, "keep")


SOURCE = "/h/deploy-src/hosts/old"


def source(name="old", **overrides):
    item = {"name": name, "path": "/h/deploy-src/hosts/" + name, "symlink": False, "is_dir": True,
            "newest_mtime": NOW - 3 * DAY, "walk_complete": True, "uid": 1, "inode": 2,
            "size_bytes": 4096}
    item.update(overrides)
    return item


def references(**overrides):
    refs = {"complete": True, "reason": None, "projects": {"live": "hosted_runtime"},
            "invalid_records": ["sandbox-host-broken-sandbox"],
            "leases": ["host-apply-applying-sandbox.lease"], "all": None}
    refs.update(overrides)
    return refs


class HostedSources(unittest.TestCase):
    def keep(self, item, refs=None, containers=(), policy=None, pins=None, in_use=()):
        return kp.hosted_source_keep(item, references() if refs is None else refs, list(containers),
                                     policy or host_policy(), now=NOW, pins=pins or {}, in_use=in_use)

    def test_an_idle_unreferenced_source_is_an_orphan(self):
        self.assertIsNone(self.keep(source()))

    def test_every_reference_keeps_the_source(self):
        cotenant = host_policy(cotenants=[{"name": "miu", "paths": ["/h/deploy-src/hosts/miu"]}])
        mounted = {"labels": {}, "mounts": [{"type": "bind", "source": SOURCE + "/wp-content"}]}
        cases = [
            (source(symlink=True), {}, "symlink"),
            (source(is_dir=False), {}, "not_a_directory"),
            (source("miu"), {"policy": cotenant}, "cotenant"),
            (source(), {"pins": {"hosted_source:" + SOURCE: {}}}, "pinned"),
            (source(), {"pins": {"old": {}}}, "pinned"),
            (source(), {"refs": references(complete=False, reason="stack_registry_unreadable")},
             "stack_registry_unreadable"),
            (source(), {"refs": references(all="leased")}, "leased"),
            (source("live"), {}, "hosted_runtime"),
            (source("broken"), {}, "lifetime_record_invalid"),
            (source("applying"), {}, "active_apply"),
            (source(), {"containers": [{"labels": {"com.docker.compose.project": "sandbox-host-old-prod"}}]},
             "container_use"),
            (source(), {"containers": [{"labels": {
                "com.docker.compose.project": "other",
                "com.docker.compose.project.working_dir": SOURCE + "/compose"}}]}, "container_use"),
            (source(), {"containers": [mounted]}, "container_use"),
            (source(), {"in_use": {SOURCE}}, "in_use"),
            (source(walk_complete=False), {}, "activity_unknown"),
            (source(newest_mtime=NOW - 60), {}, "recent"),
            (source(newest_mtime=None), {}, "activity_unknown"),
        ]
        for item, kwargs, reason in cases:
            with self.subTest(reason=reason, name=item["name"]):
                self.assertEqual(self.keep(item, **kwargs), reason)

    def test_selection_plans_orphans_and_reports_kept_sources(self):
        sources = {"complete": True, "items": [source(), source("live")]}
        items = kp.select_hosted_sources(sources, references(), [], host_policy(), now=NOW, pins={},
                                         in_use=())
        self.assertEqual([(i.locator, i.decision, i.reason, i.category) for i in items], [
            (SOURCE, "remove", "hosted_source_orphan", "deployment_sources"),
            ("/h/deploy-src/hosts/live", "keep", "hosted_runtime", "deployment_sources")])
        self.assertEqual(items[0].kind, "hosted_source")
        self.assertEqual(items[0].bytes, 4096)
        self.assertEqual(items[0].digest, kp.evidence_digest(2, NOW - 3 * DAY, 1))
        self.assertEqual(kp.select_hosted_sources({"complete": False}, references(), [], host_policy(),
                                                  now=NOW, pins={}, in_use=()), [])

    def test_no_source_is_planned_without_complete_container_evidence(self):
        evidence = {"docker": {"complete": False, "containers": []},
                    "hosted_sources": {"complete": True, "items": [source()]},
                    "hosted_references": references()}
        plan = kp.select(evidence, host_policy(), now=NOW, pins={})
        self.assertFalse([i for i in plan.items if i.kind == "hosted_source"])
        evidence["docker"] = {"complete": True, "containers": [], "volumes": [], "images": []}
        plan = kp.select(evidence, host_policy(), now=NOW, pins={})
        self.assertEqual([i.decision for i in plan.items if i.kind == "hosted_source"], ["remove"])


class BuildCache(unittest.TestCase):
    def cache(self, *records, total=None, records_complete=True):
        rows = [{"id": f"r{i}", "size_bytes": size, "last_used": stamp, **flags}
                for i, (size, stamp, flags) in enumerate(records)]
        return {"complete": True, "records_complete": records_complete, "records": rows,
                "total_bytes": total if total is not None else sum(r["size_bytes"] for r in rows)}

    def test_lru_trim_to_cap_with_protection_reasons(self):
        policy = host_policy(build_cache_cap="10GB")
        G = 10**9
        cache = self.cache((8 * G, 100, {}), (6 * G, 50, {}), (5 * G, 300, {"in_use": True}),
                           (9 * G, 10, {"shared": True}))
        plan = kp.plan_build_cache(cache, policy, pins={})
        self.assertTrue(plan.trim)
        self.assertEqual(plan.protected, {"in_use": 5 * G, "shared_with_images": 9 * G})
        # LRU: r1 (last used 50) then r0 (100); 28 - 14 = 14 > 10, nothing left to trim.
        self.assertEqual(plan.planned_trim_bytes, 14 * G)
        self.assertEqual(plan.excess_bytes, 4 * G)

    def test_within_cap_unknown_and_cotenant(self):
        G = 10**9
        self.assertEqual(kp.plan_build_cache(self.cache((G, 1, {})), host_policy(), pins={}).reason,
                         "within_cap")
        big = self.cache((30 * G, 1, {}))
        unknown = kp.plan_build_cache(big, host_policy(cotenants=None), pins={})
        self.assertFalse(unknown.trim)
        self.assertEqual(unknown.reason, "declarations_unavailable")
        self.assertEqual(unknown.excess_bytes, 20 * G)
        pinned = kp.plan_build_cache(big, host_policy(), pins={"build_cache": {}})
        self.assertFalse(pinned.trim)

    def test_records_unavailable_estimates_trim(self):
        G = 10**9
        plan = kp.plan_build_cache(self.cache(total=28 * G, records_complete=False), host_policy(),
                                   pins={})
        self.assertTrue(plan.trim)
        self.assertEqual(plan.planned_trim_bytes, 18 * G)


class TierKeepSet(unittest.TestCase):
    """KeepSetContext in tier_candidates (FR-001, FR-002, FR-010, FR-012)."""

    def entry(self, name, **overrides):
        value = {"name": name, "path": f"/d/{name}", "size_bytes": 10, "size_state": "measured",
                 "mtime": NOW - 3 * DAY, "is_workspace": "-workspace-" in name, "containers": [],
                 "registry": False, "active_job": False, "indexed": False, "hosted": False,
                 "protections": []}
        value.update(overrides)
        return value

    def inventory(self, *entries, **extra):
        return {"entries": list(entries), "volumes": [], "scratch": [], "leases": {},
                "status": "complete", "engine_complete": True,
                "deployment_inventory_complete": True, **extra}

    def select(self, inventory, **context):
        return reclaim.tier_candidates(inventory, "safe", now=NOW,
                                       keep_set=reclaim.KeepSetContext(**context))

    def test_legacy_selection_is_unchanged_without_context(self):
        inventory = self.inventory(
            self.entry("a-workspace-1", mtime=NOW - 10 * DAY), self.entry("base", mtime=NOW - 10 * DAY),
            self.entry("b-workspace-2", size_state="not_measured", size_bytes=None, mtime=NOW - 10 * DAY),
            self.entry("c-workspace-3"))
        legacy = reclaim.tier_candidates(inventory, "safe", now=NOW)
        # 7-day window, BASE needs tier all, unmeasured is skipped.
        self.assertEqual([c.display_name for c in legacy.candidates], ["a-workspace-1"])
        self.assertIn("size_unmeasured", {row["reason"] for row in legacy.skipped})
        self.assertNotIn("size_state", legacy.candidates[0].to_dict())

    def test_keepset_window_base_unmeasured_and_kept_names(self):
        inventory = self.inventory(
            self.entry("a-workspace-1"), self.entry("base"),
            self.entry("b-workspace-2", size_state="not_measured", size_bytes=None),
            self.entry("c-workspace-3", mtime=NOW - 3600),
            self.entry("d-workspace-4"), self.entry("e-workspace-5"),
            self.entry("f-workspace-6", containers=[{"id": "c", "running": False}]))
        selection = self.select(inventory, kept_names={"d-workspace-4": "pinned"},
                                check=lambda entry, finished: "unpushed" if entry.name == "e-workspace-5" else None)
        chosen = {c.display_name: c for c in selection.candidates}
        self.assertEqual(set(chosen), {"a-workspace-1", "base", "b-workspace-2"})
        self.assertEqual(chosen["base"].reason, "idle_base_checkout")
        self.assertEqual(chosen["b-workspace-2"].to_dict()["size_state"], "unmeasured")
        reasons = {row["display_name"]: row["reason"] for row in selection.skipped}
        self.assertEqual(reasons["c-workspace-3"], "recent_activity")
        self.assertEqual(reasons["d-workspace-4"], "pinned")
        self.assertEqual(reasons["e-workspace-5"], "unpushed")
        self.assertEqual(reasons["f-workspace-6"], "container_use")

    def test_finished_job_workspace_retires_with_its_stack(self):
        own = {"id": "c1", "name": "c1", "running": True, "project": "sandbox-x-workspace-1"}
        foreign = {"id": "c2", "name": "c2", "running": False, "project": "sandbox-other"}
        seen = []
        inventory = self.inventory(
            self.entry("x-workspace-1", mtime=NOW - 60, finished_job_idle=True, containers=[own]),
            self.entry("y-workspace-2", mtime=NOW - 60, finished_job_idle=True, containers=[foreign]),
            self.entry("z-workspace-3", mtime=NOW - 60, finished_job_idle=True, active_job=True))
        selection = self.select(inventory, check=lambda e, finished: seen.append((e.name, finished)))
        self.assertEqual([c.display_name for c in selection.candidates], ["x-workspace-1"])
        self.assertEqual(selection.candidates[0].reason, "finished_job_idle")
        self.assertIn(("x-workspace-1", True), seen)
        reasons = {row["display_name"]: row["reason"] for row in selection.skipped}
        self.assertEqual(reasons["y-workspace-2"], "bound_container_protected")
        self.assertEqual(reasons["z-workspace-3"], "active_job")

    def test_activity_mtime_ignores_git_metadata_but_plan_keeps_probe_mtime(self):
        probe = NOW - 60
        inventory = self.inventory(self.entry("a-workspace-1", mtime=probe))
        kept = self.select(inventory)
        self.assertEqual(kept.candidates, ())
        selection = self.select(inventory, activity_mtimes={"a-workspace-1": NOW - 3 * DAY})
        self.assertEqual(selection.candidates[0].mtime, probe)

    def test_scratch_is_a_safe_item_when_expired(self):
        inventory = self.inventory(scratch=[
            {"name": ".drive-volume-fallbacks-1", "path": "/r/.drive-volume-fallbacks-1",
             "size_bytes": None, "mtime": NOW - 3 * DAY},
            {"name": ".drive-volume-fallbacks-2", "path": "/r/.drive-volume-fallbacks-2",
             "size_bytes": 4, "mtime": NOW - 60}])
        legacy = reclaim.tier_candidates(inventory, "safe", now=NOW)
        self.assertEqual(legacy.candidates, ())
        selection = self.select(inventory)
        self.assertEqual([c.display_name for c in selection.candidates], [".drive-volume-fallbacks-1"])


class Reporting(unittest.TestCase):
    def test_legacy_glob_report_only_for_first_seven_runs(self):
        rows = [{"display_name": "lenzora-workspace-1", "bytes": 5}, {"display_name": "x", "bytes": 1}]
        report = kp.legacy_glob_report(["lenzora*"], rows, run_index=7)
        self.assertEqual(report["globs"]["lenzora*"], {"count": 1, "bytes": 5})
        self.assertIsNone(kp.legacy_glob_report(["lenzora*"], rows, run_index=8))

    def test_reconcile_attribution(self):
        report = kp.reconcile_attribution(
            used_bytes=100, categories={"a": 50, "b": None}, unknown_bytes=20,
            unreadable={"b": "not readable without privilege"},
            capacity_before={"used_bytes": 130}, capacity_after={"used_bytes": 100},
            removal_attributed_bytes=25)
        self.assertEqual((report["attributed_bytes"], report["unexplained_bytes"]), (50, 30))
        self.assertEqual(report["net_change_bytes"], -30)
        self.assertEqual(report["removal_attributed_bytes"], 25)
        self.assertEqual(report["unreadable"], {"b": "not readable without privilege"})

    def test_kept_by_reason_counts_bytes(self):
        items = [kp.KeepSetItem("volume", "v1", "sandbox", "b", "keep", "recent", 5),
                 kp.KeepSetItem("volume", "v2", "sandbox", "b", "keep", "recent", None)]
        self.assertEqual(kp.kept_by_reason(items),
                         {"recent": {"count": 2, "bytes": 5, "unmeasured": 1}})


if __name__ == "__main__":
    unittest.main()
