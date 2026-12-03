"""Spec 090 keep-set safety boundaries (round-2 review findings 1-7).

Seeded hosts and injected runners only: no Docker, no git, no ``/proc``, no
remote and no parent environment.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest import mock

from sandbox.resources import remote
from sandbox.resources.keepset import apply as ap
from sandbox.resources.keepset import evidence as ev
from sandbox.resources.keepset import policy as kp
from sandbox.resources.keepset import routine as keepset
from sandbox.resources.keepset.policy import KeepSetItem, evidence_digest
from sandbox.resources.reclaim_service import EvidenceLost
from sandbox.resources.workspace_teardown import teardown_workspace_stack

import tests.test_cleanup_routine_keepset as routine_base
import tests.test_keepset_apply as apply_base
import tests.test_reclaim_stray_containers as stray_base

PROJECT = routine_base.PROJECT
CID, NID, DB = routine_base.CID, routine_base.NID, routine_base.DB
SID = "5" * 64
PKG = "sandbox-gone-workspace-9_node-modules"


# --------------------------------------------------------------------------
# Finding 1: every teardown check precedes the first stop or remove
# --------------------------------------------------------------------------

class ScopedEngine(stray_base.Engine):
    """The stray engine plus one Compose volume and full-ID member listings."""

    def __init__(self, *records, volumes=()):
        super().__init__(*records)
        self.volumes = list(volumes)

    def __call__(self, argv, timeout):
        if argv[:4] == ["docker", "volume", "ls", "--format"]:
            self.calls.append(list(argv))
            return 0, (stray_base.PROJECT + "\n") if self.volumes else "", ""
        if argv[:4] == ["docker", "volume", "ls", "-q"]:
            self.calls.append(list(argv))
            return 0, "".join(name + "\n" for name in self.volumes), ""
        if argv[:4] == ["docker", "ps", "-aq", "--no-trunc"] and "--filter" in argv:
            self.calls.append(list(argv))
            want = argv[-1].split("=", 2)[2]
            return 0, "".join(i + "\n" for i, c in self.containers.items() if self.project(c) == want), ""
        return super().__call__(argv, timeout)


class TeardownOrder(unittest.TestCase):
    def setUp(self):
        self.stray = stray_base.container()
        self.plan = [stray_base.planned(self.stray)]

    def teardown(self, engine, **kwargs):
        return teardown_workspace_stack(engine, stray_base.WS, [stray_base.ID], strays=self.plan,
                                        checkout=stray_base.CHECKOUT, **kwargs)

    def test_unapproved_compose_volume_leaves_the_planned_stray_untouched(self):
        volume = stray_base.PROJECT + "_db"
        engine = ScopedEngine(self.stray, volumes=[volume])
        outcome = self.teardown(engine, scope={"containers": [stray_base.ID], "volumes": [],
                                               "networks": []})
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["failures"], ["unapproved_stack_member:volume:" + volume])
        self.assertEqual(engine.mutations(), [])
        self.assertIn(stray_base.ID, engine.containers)

    def test_keepset_request_without_a_scope_is_refused_before_any_engine_call(self):
        for scope in (None, {"containers": []}, {"containers": "x", "volumes": [], "networks": []}):
            with self.subTest(scope=scope):
                engine = ScopedEngine(self.stray)
                outcome = self.teardown(engine, scope=scope, require_scope=True)
                self.assertEqual((outcome["ok"], outcome["failures"]),
                                 (False, ["invalid_teardown_scope"]))
                self.assertEqual(engine.calls, [])

    def test_a_planned_stray_outside_the_scope_is_refused(self):
        engine = ScopedEngine(self.stray)
        outcome = self.teardown(engine, scope={"containers": [], "volumes": [], "networks": []})
        self.assertEqual(outcome["failures"], ["unapproved_stack_member:container:" + stray_base.ID])
        self.assertEqual(engine.mutations(), [])

    def test_an_approved_stray_is_removed_once_every_check_passed(self):
        engine = ScopedEngine(self.stray)
        outcome = self.teardown(engine, scope={"containers": [stray_base.ID], "volumes": [],
                                               "networks": []})
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["strays_removed"], [stray_base.ID])

    def test_the_host_program_requires_a_scope_for_a_keepset_request(self):
        for extra in ({"teardown_scope": None}, {"require_teardown_scope": True}):
            with self.subTest(extra=extra):
                calls, exists = self.run_program(extra)
                self.assertEqual(calls[0][1]["require_scope"], True)
                self.assertIsNone(calls[0][1]["scope"])
                self.assertTrue(exists)
        calls, _exists = self.run_program({})
        self.assertEqual(calls[0][1]["require_scope"], False)

    def run_program(self, extra):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deploy = home / "deploy-src"
            path = deploy / stray_base.WS
            path.mkdir(parents=True)
            (path / "source").write_text("keep")
            runtime = home / "runtime"
            request = {"action": "reclaim", "run_id": "a" * 32, "budget_seconds": 30,
                       "candidates": [{"seq": 1, "kind": "worktree", "locator": str(path),
                                       "reason": "orphan", "remove_containers": [], **extra}]}
            source = remote._program(request).split("\nACTIONS = {", 1)[0]
            scope = {}
            exec(source, scope)  # noqa: S102 -- the shipped probe body, as the host runs it
            calls = []
            real = scope["teardown_workspace_stack"]

            def spy(*args, **kwargs):
                calls.append((args, kwargs))
                return real(lambda argv, timeout: (0, "", ""), *args[1:], **kwargs)

            scope.update(HOME=home, DEPLOY=deploy, RUNTIME=runtime,
                         DELETION_DIR=runtime / "deletions", hosted_site_names=lambda: set(),
                         reconcile_after_removal=lambda *a: {}, run=lambda *a: (0, "", ""),
                         teardown_workspace_stack=spy)
            scope["reclaim_run"]()
            return calls, path.exists()


# --------------------------------------------------------------------------
# Findings 2, 3, 5, 7 on a seeded keep-set host
# --------------------------------------------------------------------------

class SeededHost(routine_base.KeepSetCase):
    def setUp(self):
        super().setUp()
        labels = {"com.docker.compose.project": PROJECT}
        self.runner.stacks[PROJECT] = {
            "containers": [{"Id": CID, "Name": "/clean-wp", "State": {"Running": False},
                            "Config": {"Labels": labels}}],
            "volumes": [{"Name": DB, "Labels": labels}],
            "networks": [{"Id": NID, "Name": PROJECT + "_default", "Containers": {CID: {}},
                          "Labels": {**labels, "net.owner": "miu"}}],
        }
        self.config = {"resources": {"cleanup_policy": routine_base.POLICY}}
        self.workspace = f"worktree:{self.deploy / 'clean-workspace-1'}"

    def policy(self, **cotenant):
        policy = dict(routine_base.POLICY)
        policy["cotenants"] = [{"name": "miu", "tmp_globs": ["miu-*"], **cotenant}]
        return kp.parse_policy({"resources": {"cleanup_policy": policy}})

    def revalidate(self, item, policy=None):
        check = keepset.probe_revalidator(self.env, deadline=time.monotonic() + 60,
                                          policy=policy or self.policy())
        return check(item), check

    def worktree(self, **extra):
        return {"seq": 1, "kind": "worktree", "locator": str(self.deploy / "clean-workspace-1"),
                "display_name": "clean-workspace-1", "class": "ORPHAN", "reason": "orphan",
                "bytes": 32, "mtime": self.old, **extra}


class NetworkAndStrayProtection(SeededHost):
    """Finding 2: networks and bound strays are checked for pins and co-tenants."""

    def add_stray(self, name="/runner", labels=None):
        self.runner.stacks["unrelated"] = {"containers": [
            {"Id": SID, "Name": name, "State": {"Running": False},
             "Config": {"Labels": labels or {}}}]}
        return self.worktree(remove_containers=[{"id": SID, "fingerprint": "f" * 64}])

    def test_a_pinned_or_cotenant_network_keeps_the_workspace(self):
        cases = (
            ("stack_pinned", {f"network:{NID}": {"pinned_at": "t"}}, {}),
            ("stack_pinned", {PROJECT + "_default": {"pinned_at": "t"}}, {}),
            ("stack_cotenant", {}, {"network_names": [PROJECT + "_*"]}),
            # Only the network carries this label: the network itself is checked.
            ("stack_cotenant", {}, {"docker_labels": ["net.owner=miu"]}),
        )
        for reason, pins, cotenant in cases:
            with self.subTest(reason=reason, pins=pins, cotenant=cotenant):
                ev.write_pins(self.env.store_root, pins)
                self.assertEqual(self.revalidate(self.worktree(), self.policy(**cotenant))[0], reason)
        # The preview keeps it too, with the same evidence.
        ev.write_pins(self.env.store_root, {f"network:{NID}": {"pinned_at": "t"}})
        preview = keepset.preview(self.service(), self.env, host_config=self.config)
        self.assertIn({"identity": self.workspace, "reason": "stack_pinned"},
                      preview["summary"]["workspaces_kept"])
        self.run_once()
        self.assertEqual(self.host.reclaimed, [])

    def test_a_pinned_or_cotenant_bound_stray_keeps_the_workspace(self):
        item = self.add_stray(name="/miu-runner")
        self.assertEqual(self.revalidate(item, self.policy(container_globs=["miu-*"]))[0],
                         "stack_cotenant")
        item = self.add_stray(labels={"com.docker.compose.project": "miu-tools"})
        self.assertEqual(self.revalidate(item, self.policy(compose_projects=["miu-tools"]))[0],
                         "stack_cotenant")
        item = self.add_stray(labels={"owner": "miu"})
        self.assertEqual(self.revalidate(item, self.policy(docker_labels=["owner=miu"]))[0],
                         "stack_cotenant")
        item = self.add_stray()
        ev.write_pins(self.env.store_root, {f"container:{SID}": {"pinned_at": "t"}})
        self.assertEqual(self.revalidate(item)[0], "stack_pinned")
        ev.write_pins(self.env.store_root, {})
        reason, check = self.revalidate(item)
        self.assertIsNone(reason)
        # The scope sent to the teardown names the planned stray.
        self.assertIn(SID, check.scopes[item["locator"]]["containers"])

    def test_the_preview_checks_bound_strays_too(self):
        item = self.add_stray(name="/miu-runner")
        result = keepset.KeepSetRun(self.policy(container_globs=["miu-*"]), [],
                                    {"data": {"candidates": [item]}}, {}, {}, {}, {},
                                    frozenset(), None)
        kept = []
        self.assertEqual(keepset.preview_items(result, self.env, kept), [])
        self.assertEqual(kept, [{"identity": self.workspace, "reason": "stack_cotenant"}])

    def test_an_unreadable_bound_stray_stops_the_run(self):
        item = self.add_stray()
        real = self.runner.__call__

        def failing(argv, timeout):
            if argv[:3] == ["docker", "container", "inspect"] and SID in argv:
                return 1, "", "Cannot connect to the Docker daemon"
            return real(argv, timeout)

        self.env = replace(self.env, run=failing)
        with self.assertRaises(EvidenceLost):
            self.revalidate(item)

    def test_the_routine_marks_every_workspace_request_as_keepset(self):
        self.run_once()
        self.assertEqual(self.reclaimed_names(), ["clean-workspace-1"])
        self.assertIs(self.host.reclaimed[0]["require_teardown_scope"], True)


class PackageVolumes(SeededHost):
    """Finding 3: standalone package volumes get the live volume checks."""

    def setUp(self):
        super().setUp()
        self.volume_labels = {"com.docker.compose.project": "sandbox-gone-workspace-9",
                              "com.docker.compose.volume": "node-modules"}
        self.volume_users = []
        self.block["volumes"] = [{"name": PKG, "size_bytes": 10, "mounted_running": False}]
        real = self.runner.__call__

        def run(argv, timeout):
            if argv == ["docker", "volume", "ls", "-q"]:
                return 0, routine_base.ANON + "\n" + PKG + "\n", ""
            if argv[:3] == ["docker", "volume", "inspect"] and PKG in argv:
                rows = [{"Name": PKG, "Labels": self.volume_labels, "CreatedAt": "2026-01-01T00:00:00Z"}]
                rows += json.loads(real(["docker", "volume", "inspect", routine_base.ANON], timeout)[1]) \
                    if routine_base.ANON in argv else []
                return 0, json.dumps(rows), ""
            if argv[:4] == ["docker", "ps", "-aq", "--no-trunc"] and argv[-1] == "volume=" + PKG:
                return 0, "".join(user + "\n" for user in self.volume_users), ""
            return real(argv, timeout)

        self.env = replace(self.env, run=run)

    def item(self):
        return {"seq": 1, "kind": "volume", "locator": PKG, "display_name": PKG,
                "class": "VOLUME", "reason": "workspace_scoped_volume_orphaned", "bytes": 10}

    def planned_volume(self, policy=None):
        result = keepset.plan_keepset(self.service(), policy or self.policy(), self.env,
                                      budget_seconds=60)
        volume = [row for row in result.probe_candidates if row.get("kind") == "volume"]
        kept = {row["locator"]: row["reason"] for row in result.probe_data.get("skipped") or ()
                if row.get("kind") == "volume"}
        return volume, kept.get(PKG)

    def test_an_owned_idle_package_volume_is_planned_and_revalidated(self):
        volumes, _kept = self.planned_volume()
        self.assertEqual([row["locator"] for row in volumes], [PKG])
        self.assertIsNone(self.revalidate(self.item())[0])

    def test_pins_cotenants_labels_and_users_keep_it_at_planning_and_before_removal(self):
        cases = (
            ("pinned", lambda: ev.write_pins(self.env.store_root, {f"volume:{PKG}": {"pinned_at": "t"}}), {}),
            ("cotenant", lambda: self.volume_labels.update({"owner": "miu"}), {"docker_labels": ["owner=miu"]}),
            ("cotenant", lambda: None, {"volume_globs": ["sandbox-gone-*"]}),
            ("unknown_ownership", lambda: self.volume_labels.update(
                {"com.docker.compose.project": "someone-else"}), {}),
            ("unknown_ownership", lambda: self.volume_labels.clear(), {}),
        )
        for reason, arrange, cotenant in cases:
            with self.subTest(reason=reason, cotenant=cotenant):
                saved = dict(self.volume_labels)
                arrange()
                policy = self.policy(**cotenant)
                volumes, kept = self.planned_volume(policy)
                self.assertEqual((volumes, kept), ([], reason))
                self.assertEqual(self.revalidate(self.item(), policy)[0], reason)
                self.volume_labels.clear()
                self.volume_labels.update(saved)
                ev.write_pins(self.env.store_root, {})

    def test_a_container_attached_since_the_plan_keeps_it(self):
        self.volume_users.append("7" * 64)
        self.assertEqual(self.revalidate(self.item())[0], "container_use")

    def test_engine_loss_before_removal_stops_the_run(self):
        real = self.env.run

        def down(argv, timeout):
            if argv[:3] == ["docker", "volume", "inspect"]:
                return 1, "", "Cannot connect to the Docker daemon"
            return real(argv, timeout)

        self.env = replace(self.env, run=down)
        with self.assertRaises(EvidenceLost):
            self.revalidate(self.item())

    def test_policy_rule(self):
        policy = self.policy(volume_globs=["miu_*"])
        labels = {"com.docker.compose.project": "sandbox-x-workspace-1",
                  "com.docker.compose.volume": "node-modules"}
        name = "sandbox-x-workspace-1_node-modules"
        self.assertIsNone(kp.package_volume_keep(name, labels, [], policy, {}))
        self.assertEqual(kp.package_volume_keep(name, labels, ["c1"], policy, {}), "container_use")
        self.assertEqual(kp.package_volume_keep(name, labels, [], policy, {name: {}}), "pinned")
        self.assertEqual(kp.package_volume_keep(
            name, {**labels, "com.docker.compose.project": "sandbox-host-x"}, [], policy, {}),
            "unknown_ownership")


class ProbeIndeterminate(SeededHost):
    """Finding 5: an unknown probe answer stops the run as partial."""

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
        self.runner.stacks.clear()
        self.original = self.host.reclaim

    def answer_second_with(self, response):
        def reclaim(candidates, **kwargs):
            if self.host.batches:
                self.host.batches.append([item["locator"] for item in candidates])
                if isinstance(response, Exception):
                    raise response
                return response
            return self.original(candidates, **kwargs)

        self.host.reclaim = reclaim

    def assert_stopped_partial(self, record):
        applied = record["keep_set"]["applied"]
        self.assertEqual(applied["stopped"], "probe_indeterminate")
        self.assertEqual(applied["probe_status"], "partial")
        self.assertEqual((record["outcome"], record["reason"]), ("reclaimed", "partial"))
        self.assertEqual(record["removed"], 1)
        # No host-local item is removed after an unknown probe answer.
        self.assertEqual(self.runner.removals(), [])
        self.assertTrue((self.tmp / "old-build").exists())

    def test_an_error_response_keeps_earlier_outcomes_and_stops(self):
        for response in ({"ok": False, "reason": "manifest_unavailable"},
                         {"ok": True, "outcomes": []},
                         {"ok": True, "outcomes": [{"seq": 99, "status": "removed"}]},
                         RuntimeError("connection reset")):
            with self.subTest(response=response):
                self.host.batches.clear()
                self.host.reclaimed.clear()
                self.runner.calls.clear()
                self.answer_second_with(response)
                payload = self.run_once()
                self.assertEqual(len(self.host.batches), 2)
                self.assert_stopped_partial(payload["run"])

    def test_a_cleanup_without_outcomes_never_reaches_host_items(self):
        service = self.service()
        result = keepset.plan_keepset(service, self.policy(), self.env, budget_seconds=60)
        for payload in ({"ok": False, "status": "indeterminate", "error": {"code": "plan_indeterminate"}},
                        {"ok": False, "status": "indeterminate", "data": {"outcomes": []}}):
            with self.subTest(payload=payload), \
                    mock.patch.object(service, "cleanup", return_value=payload):
                applied = keepset.execute(service, result, self.env, run_id="a" * 32,
                                          trigger="scheduled_routine",
                                          deadline=time.monotonic() + 60)
            self.assertEqual(applied["stopped"], "probe_indeterminate")
            self.assertIsNone(applied["host"])
        self.assertEqual(self.runner.removals(), [])


class IncompletePreview(SeededHost):
    """Finding 7: missing evidence returns no plan id and writes no preview."""

    def test_missing_evidence_preview_has_no_plan_and_no_file(self):
        shutil.rmtree(self.proc)
        preview = keepset.preview(self.service(), self.env, host_config=self.config)
        self.assertIsNone(preview["plan_id"])
        self.assertIsNone(preview["preview_path"])
        self.assertIn("process_table", preview["missing"])
        self.assertEqual((preview["items"], preview["item_count"]), ([], 0))
        directory = self.env.store_root / keepset.PREVIEW_DIR
        self.assertEqual(sorted(directory.iterdir()) if directory.exists() else [], [])

    def test_the_cli_reports_it_as_incomplete(self):
        from sandbox.commands import resources

        report = {"plan_id": None, "missing": ["process_table"], "items": []}
        with mock.patch.object(keepset, "preview", return_value=report), \
                mock.patch.object(keepset.HostEnv, "from_host", return_value=self.env), \
                mock.patch("sandbox.core._config.load_config", return_value=self.config), \
                mock.patch("sandbox.resources.context.reclaim_service", return_value=None):
            envelope = resources._routine_keepset_operation(None, "--routine-preview")
        self.assertFalse(envelope["ok"])
        self.assertEqual((envelope["status"], envelope["error"]["code"]),
                         ("incomplete", "safety_evidence_missing"))


# --------------------------------------------------------------------------
# Findings 4 and 5: orphan hosted source removal
# --------------------------------------------------------------------------

class SourceRemoval(apply_base.Harness):
    def setUp(self):
        super().setUp()
        self.home = self.dir / "home"
        self.root = self.home / "deploy-src" / "hosts"

    make = apply_base.HostedSource.make
    apply = apply_base.HostedSource.apply

    def victim(self):
        victim = self.dir / "elsewhere"
        victim.mkdir()
        (victim / "keep").write_text("precious")
        return victim

    def test_a_directory_swapped_for_a_symlink_is_never_followed(self):
        item = self.make()
        victim = self.victim()
        real_stat = os.stat
        source = Path(item.locator)

        def swap(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == "wp" and kwargs.get("dir_fd") is not None and not (source / "wp.real").exists():
                os.rename(source / "wp", source / "wp.real")
                os.symlink(victim, source / "wp")
            return info

        with mock.patch("os.stat", swap):
            status = ap._remove_hosted_source(item, run=apply_base.FakeDocker(), sandbox_home=self.home)
        self.assertEqual(status, ("failed", "partial_removal_detected"))
        self.assertEqual((victim / "keep").read_text(), "precious")

    def test_a_same_filesystem_bind_mount_of_a_subdirectory_is_never_entered(self):
        item = self.make()
        # A bind mount elsewhere whose root is the source's wp directory: its
        # mount point stats as wp itself (same device and inode).
        point = self.dir / "bindpoint"
        os.symlink(Path(item.locator) / "wp", point)
        mounts = apply_base.FakeDocker(mounts=(0, f"/\n{point}\n", ""))
        status = ap._remove_hosted_source(item, run=mounts, sandbox_home=self.home)
        self.assertEqual(status, ("failed", "mount_inside_source"))
        self.assertTrue(Path(item.locator, "wp", "f").exists())

    def test_a_mount_point_below_a_directory_is_refused_by_path(self):
        item = self.make()
        canonical = os.path.realpath(item.locator)
        self.assertEqual(ap.remove_tree_nofollow(canonical, ["/", canonical + "/wp"]), "mount")
        self.assertTrue(Path(item.locator, "wp", "f").exists())
        self.assertIsNone(ap.remove_tree_nofollow(canonical, ["/"]))
        self.assertFalse(Path(item.locator).exists())

    def test_the_privileged_retry_uses_the_same_walk_never_rm(self):
        item = self.make()
        docker = apply_base.FakeDocker()

        def denied(*_args, **_kwargs):
            raise PermissionError("root-owned")

        with mock.patch("os.unlink", denied):
            status = ap._remove_hosted_source(item, run=docker, sandbox_home=self.home)
        self.assertEqual(status, ("failed", "partial_removal_detected"))
        sudo = [call for call in docker.calls if call[:2] == ["sudo", "-n"]]
        self.assertEqual(len(sudo), 1)
        self.assertEqual(sudo[0][2:5], ["python3", "-I", "-c"])
        self.assertEqual(sudo[0][-1], os.path.realpath(item.locator))
        self.assertIn("O_NOFOLLOW", sudo[0][5])
        self.assertNotIn("rm", sudo[0][:5])
        compile(sudo[0][5], "remover", "exec")

    def test_an_unreadable_mount_table_under_the_lock_stops_the_run(self):
        path = self.dir / "old-tmp"
        path.mkdir()
        os.utime(path, (apply_base.OLD, apply_base.OLD))
        info = path.lstat()
        first = KeepSetItem("tmp", str(path), "sandbox", "dedicated_host", "remove", "idle_tmp",
                            digest=evidence_digest(info.st_ino, apply_base.OLD, info.st_uid))
        source = self.make()
        later = self.make("later")

        class Flaky(apply_base.FakeDocker):
            reads = 0

            def __call__(self, argv, timeout):
                if argv[0] == "findmnt":
                    Flaky.reads += 1
                    # Readable when the item is revalidated, not under the lock.
                    if Flaky.reads >= 2:
                        self.calls.append(list(argv))
                        return 1, "", "findmnt: cannot read"
                return super().__call__(argv, timeout)

        result = self.apply([first, source, later], Flaky())
        self.assertEqual(result["stopped"], "mount_table")
        self.assertEqual([(o["status"], o["reason"]) for o in result["outcomes"]],
                         [("removed", "removed"), ("skipped", "stopped_mount_table"),
                          ("skipped", "stopped_mount_table")])
        self.assertTrue(Path(source.locator, "wp", "f").exists())
        self.assertTrue(Path(later.locator, "wp", "f").exists())


# --------------------------------------------------------------------------
# Finding 6: the reaper forgets only this host's own copy
# --------------------------------------------------------------------------

class ReaperRemote(unittest.TestCase):
    def setUp(self):
        import tests.test_target_lifetime as lifetime

        self.lifetime = lifetime
        self.home = Path(tempfile.mkdtemp(prefix="sb-reaper-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def reap_with(self, get_remote):
        from sandbox.hosting import stack_registry
        from sandbox.hosting.lifetime import reaper

        lifetime = self.lifetime
        data = lifetime.stack_record("demo", expires=lifetime.hs.to_rfc3339(lifetime.NOW - 60))
        data["updated_at"] = lifetime.hs.to_rfc3339(lifetime.NOW - 3 * 86400)
        lifetime._write_record(self.home, data)
        with mock.patch("sandbox.core._paths.RUNTIME_DIR", self.home / "runtime"), \
                mock.patch("sandbox.core._remote.get_remote", get_remote):
            with stack_registry.locked() as registry:
                (stack_registry.stack_dir("demo") / "source").mkdir(parents=True)
                registry.put({"remote": "edge", "slug": "demo", "project": "hub-demo",
                              "environment": "sandbox", "worktrees": [], "copy_id": "0000000a"})
            result = reaper.reap(self.home, now=lifetime.NOW, run_id="run1", confirm=True,
                                 runner=lifetime.FakeShell())
            stacks = stack_registry.read()["stacks"]
            directory = stack_registry.stack_dir("demo")
        rows = {row["compose_project"]: row["host_stacks"] for row in result["outcomes"]}
        return rows["sandbox-host-hub-demo-sandbox"], stacks, directory

    def test_a_copy_made_through_another_machine_is_kept(self):
        rows, stacks, directory = self.reap_with(mock.Mock(return_value={"ssh": "ops@elsewhere"}))
        self.assertEqual(rows, [{"slug": "demo", "remote": "edge", "status": "kept",
                                 "reason": "other_remote"}])
        self.assertEqual(sorted(stacks), ["edge/demo"])
        self.assertTrue(directory.exists())

    def test_an_unreadable_remote_registry_keeps_the_copy(self):
        rows, stacks, _directory = self.reap_with(mock.Mock(side_effect=OSError("unreadable")))
        self.assertEqual(rows[0]["reason"], "remote_unverified")
        self.assertEqual(sorted(stacks), ["edge/demo"])

    def test_this_hosts_own_copy_is_forgotten(self):
        rows, stacks, directory = self.reap_with(mock.Mock(return_value=None))
        self.assertEqual(rows, [{"slug": "demo", "status": "removed", "stack_dir": "removed"}])
        self.assertEqual(stacks, {})
        self.assertFalse(directory.exists())


class ReleaseComparesTheCopy(unittest.TestCase):
    """Finding 6: the lifetime store releases only the copy the caller read."""

    def setUp(self):
        import tests.test_target_lifetime as lifetime

        self.lifetime = lifetime
        self.home = Path(tempfile.mkdtemp(prefix="sb-release-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        lifetime._write_record(self.home, lifetime.stack_record("demo", copy_id="0000000a"))
        self.project = lifetime.hs.compose_project_for("hub-demo", "sandbox")

    def release(self, **fields):
        hs = self.lifetime.hs
        request = {"op": "release", "now": hs.to_rfc3339(self.lifetime.NOW),
                   "caller": self.lifetime.OWNER_B, "compose_project": self.project,
                   "force_owner": True, **fields}
        return hs.handle(request, str(self.home), free_paths=())

    def test_another_copy_is_never_released(self):
        refused = self.release(expect_copy_id="0000000b")
        self.assertEqual(refused.get("code"), self.lifetime.hs.COPY_CHANGED)
        self.assertIn(self.project, self.lifetime.hs.Store(self.home).load()[0])
        self.assertTrue(self.release(expect_copy_id="0000000a")["result"]["released"])
        self.assertNotIn(self.project, self.lifetime.hs.Store(self.home).load()[0])


if __name__ == "__main__":
    unittest.main()
