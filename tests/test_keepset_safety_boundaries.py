"""Spec 090 keep-set safety boundaries (round-2 findings 1-7, round-3 findings 1-5).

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
            home = Path(tmp).resolve()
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

            scope.update(HOME=home, HOME_AS_GIVEN=str(home), DEPLOY=deploy, RUNTIME=runtime,
                         DELETION_DIR=runtime / "deletions", hosted_site_names=lambda: set(),
                         reconcile_after_removal=lambda *a: {}, run=lambda *a: (0, "", ""),
                         teardown_workspace_stack=spy, read_mount_points=lambda: ["/"])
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


class PackageVolumeHost(SeededHost):
    """A seeded host with one orphan workspace package volume."""

    def setUp(self):
        super().setUp()
        self.volume_labels = {"com.docker.compose.project": "sandbox-gone-workspace-9",
                              "com.docker.compose.volume": "node-modules"}
        self.volume_users = []
        self.created = "2026-01-01T00:00:00Z"
        self.mountpoint = "/var/lib/docker/volumes/" + PKG + "/_data"
        self.data_mtime = None
        self.block["volumes"] = [{"name": PKG, "size_bytes": 10, "mounted_running": False}]
        real = self.runner.__call__

        def run(argv, timeout):
            if argv == ["docker", "volume", "ls", "-q"]:
                return 0, routine_base.ANON + "\n" + PKG + "\n", ""
            if argv[:3] == ["sudo", "-n", "stat"] and PKG in argv[-1]:
                return (1, "", "") if self.data_mtime is None else (0, f"{self.data_mtime:.0f}\n", "")
            if argv[:3] == ["sudo", "-n", "find"] and self.data_mtime is not None:
                # The planning snapshot's data-directory mtimes.
                return 0, f"{self.data_mtime:.1f} /var/lib/docker/volumes/{PKG}\n", ""
            if argv[:3] == ["docker", "volume", "inspect"] and PKG in argv:
                rows = [{"Name": PKG, "Labels": self.volume_labels, "CreatedAt": self.created,
                         "Mountpoint": self.mountpoint}]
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

    def revalidate(self, item, policy=None):
        # The evidence the routine binds to: the planning snapshot's.
        planned = keepset.plan_keepset(self.service(), policy or self.policy(), self.env,
                                       budget_seconds=60)
        check = keepset.probe_revalidator(
            self.env, deadline=time.monotonic() + 60, policy=policy or self.policy(),
            volume_evidence=keepset.package_volume_evidence(planned.docker))
        return check(item), check

    def planned_volume(self, policy=None):
        result = keepset.plan_keepset(self.service(), policy or self.policy(), self.env,
                                      budget_seconds=60)
        volume = [row for row in result.probe_candidates if row.get("kind") == "volume"]
        kept = {row["locator"]: row["reason"] for row in result.probe_data.get("skipped") or ()
                if row.get("kind") == "volume"}
        return volume, kept.get(PKG)

class PackageVolumes(PackageVolumeHost):
    """Finding 3: standalone package volumes get the live volume checks."""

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


class ProbeHost(SeededHost):
    """A seeded host with two clean workspaces for the probe executor."""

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

class ProbeIndeterminate(ProbeHost):
    """Finding 5: an unknown probe answer stops the run as partial."""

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
        parts = ["deploy-src", "hosts", "old"]
        self.assertEqual(ap.remove_tree_nofollow(str(self.home), parts, None,
                                                 ["/", canonical + "/wp"]), "mount")
        self.assertTrue(Path(item.locator, "wp", "f").exists())
        self.assertIsNone(ap.remove_tree_nofollow(str(self.home), parts, None, ["/"]))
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
        # The un-resolved trusted root, the components and the inode the
        # walk checked under the lock; the helper repeats exactly that walk.
        info = Path(item.locator).lstat()
        self.assertEqual(json.loads(sudo[0][-1]), {
            "root": str(self.home), "components": ["deploy-src", "hosts", "old"],
            "expected": [info.st_dev, info.st_ino]})
        self.assertIn("O_NOFOLLOW", sudo[0][5])
        self.assertNotIn("rm", sudo[0][:5])
        compile(sudo[0][5], "remover", "exec")

    def test_an_unreadable_mount_table_under_the_lock_stops_the_run(self):
        path = self.dir / "old-tmp"
        path.mkdir()
        os.utime(path, (apply_base.OLD, apply_base.OLD))
        info = path.lstat()
        first = KeepSetItem("tmp", str(path), "sandbox", "dedicated_host", "remove", "idle_tmp",
                            digest=evidence_digest(info.st_ino, apply_base.OLD, info.st_uid),
                            extra={"device": info.st_dev, "inode": info.st_ino})
        source = self.make()
        later = self.make("later")

        class Flaky(apply_base.FakeDocker):
            reads = 0

            def __call__(self, argv, timeout):
                if argv[0] == "findmnt":
                    Flaky.reads += 1
                    # Readable for the /tmp removal and the source's
                    # revalidation, not under the source lock.
                    if Flaky.reads >= 3:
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

def _readable_mount_table():
    # A plain function, not a Mock: the teardown command embeds this helper's
    # source through inspect.getsource.
    return ["/"]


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
        # The guarded stack-directory removal refuses when the mount table
        # cannot be read (no /proc off Linux); pin a readable table with
        # nothing mounted below the test home, as the other removal tests do.
        with mock.patch("sandbox.core._paths.RUNTIME_DIR", self.home / "runtime"), \
                mock.patch("sandbox.core._remote.get_remote", get_remote), \
                mock.patch("sandbox.resources.workspace_teardown.read_mount_points",
                           _readable_mount_table):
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


# ==========================================================================
# Round 3
# ==========================================================================

WS = stray_base.WS


def _victim(root: Path) -> Path:
    victim = root / "elsewhere"
    (victim / "old").mkdir(parents=True)
    (victim / "old" / "keep").write_text("precious")
    return victim


class HostedSourceIdentity(apply_base.Harness):
    """Round-3 finding 1: trusted components, O_NOFOLLOW and the locked inode."""

    def setUp(self):
        super().setUp()
        self.home = self.dir / "home"
        self.root = self.home / "deploy-src" / "hosts"

    make = apply_base.HostedSource.make

    def remove(self, item, recheck, run=None):
        return ap._remove_hosted_source(item, run=run or apply_base.FakeDocker(),
                                        sandbox_home=self.home, recheck=recheck)

    def test_a_source_replaced_after_the_locked_check_is_not_removed(self):
        item = self.make()
        source = Path(item.locator)

        def replace_source(_item):
            source.rename(source.with_name("old.moved"))
            (source / "wp").mkdir(parents=True)
            (source / "wp" / "new").write_text("new")
            return None

        self.assertEqual(self.remove(item, replace_source), ("skipped", "changed"))
        self.assertEqual((source / "wp" / "new").read_text(), "new")
        self.assertTrue((source.with_name("old.moved") / "wp" / "f").exists())

    def test_a_hosts_parent_swapped_for_a_symlink_is_never_followed(self):
        item = self.make()
        victim = _victim(self.dir)

        def swap_hosts(_item):
            self.root.rename(self.root.with_name("hosts.real"))
            os.symlink(victim, self.root)
            return None

        status = self.remove(item, swap_hosts)
        self.assertEqual(status[0], "failed")
        self.assertEqual((victim / "old" / "keep").read_text(), "precious")

    def test_the_privileged_retry_carries_the_locked_identity(self):
        item = self.make()
        docker = apply_base.FakeDocker()
        source = Path(item.locator)
        info = source.lstat()

        def replace_then_deny(_item):
            source.rename(source.with_name("old.moved"))
            source.mkdir()
            (source / "new").write_text("new")
            return None

        real = ap.remove_tree_nofollow

        def denied(*args, **kwargs):
            raise PermissionError("root-owned")

        with mock.patch.object(ap, "remove_tree_nofollow", denied):
            ap._remove_hosted_source(item, run=docker, sandbox_home=self.home,
                                     recheck=replace_then_deny)
        spec = json.loads(next(c for c in docker.calls if c[:2] == ["sudo", "-n"])[-1])
        # The identity read under the lock, not the replacement's.
        self.assertEqual(spec["expected"], [info.st_dev, info.st_ino])
        self.assertNotEqual(spec["expected"][1], source.lstat().st_ino)
        self.assertIs(ap.remove_tree_nofollow, real)

    def test_a_retry_that_reports_a_changed_inode_keeps_the_source(self):
        item = self.make()

        class Changed(apply_base.FakeDocker):
            def __call__(self, argv, timeout):
                if argv[:2] == ["sudo", "-n"]:
                    self.calls.append(list(argv))
                    return 5, "", ""
                return super().__call__(argv, timeout)

        def denied(*args, **kwargs):
            raise PermissionError("root-owned")

        with mock.patch.object(ap, "remove_tree_nofollow", denied):
            status = ap._remove_hosted_source(item, run=Changed(), sandbox_home=self.home)
        self.assertEqual(status, ("skipped", "changed"))
        self.assertTrue(Path(item.locator, "wp", "f").exists())


class PrivilegedRemoverProgram(unittest.TestCase):
    """Round-3 finding 1: the sudo helper repeats the walk and the inode check."""

    def setUp(self):
        from sandbox.resources import workspace_teardown

        self.wt = workspace_teardown
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.home = self.dir / "home"
        self.source = self.home / "deploy-src" / "hosts" / "old"
        (self.source / "wp").mkdir(parents=True)
        (self.source / "wp" / "f").write_text("x")

    def helper(self, expected, mounts=("/",)):
        # The program as sudo runs it; the mount table is supplied because a
        # test host has no /proc (the real helper reads /proc/self/mountinfo).
        source = self.wt.privileged_remover_source().replace(
            "def read_mount_points():", "def read_mount_points():\n    return " + repr(list(mounts))
            + "\n\ndef _unused_read_mount_points():", 1)
        spec = json.dumps({"root": str(self.home), "components": ["deploy-src", "hosts", "old"],
                           "expected": expected})
        from tests.subprocess_support import run_test_process
        import sys

        return run_test_process([sys.executable, "-I", "-c", source, spec],
                                capture_output=True, text=True).returncode

    def identity(self):
        info = self.source.lstat()
        return [info.st_dev, info.st_ino]

    def test_another_inode_is_refused_and_nothing_removed(self):
        wrong = self.identity()
        wrong[1] += 1
        self.assertEqual(self.helper(wrong), self.wt.PRIVILEGED_REMOVER_EXIT["changed"])
        self.assertTrue((self.source / "wp" / "f").exists())

    def test_a_symlinked_component_fails_the_walk(self):
        victim = _victim(self.dir)
        expected = [victim.lstat().st_dev, (victim / "old").lstat().st_ino]
        hosts = self.home / "deploy-src" / "hosts"
        hosts.rename(hosts.with_name("hosts.real"))
        os.symlink(victim, hosts)
        self.assertEqual(self.helper(expected), 1)
        self.assertEqual((victim / "old" / "keep").read_text(), "precious")

    def test_a_mount_below_the_source_is_refused(self):
        mount = os.path.realpath(self.source / "wp")
        self.assertEqual(self.helper(self.identity(), ("/", mount)),
                         self.wt.PRIVILEGED_REMOVER_EXIT["mount"])
        self.assertTrue((self.source / "wp" / "f").exists())

    def test_the_locked_inode_is_removed(self):
        self.assertEqual(self.helper(self.identity()), 0)
        self.assertFalse(self.source.exists())


class PresentOwnerVolumes(SeededHost):
    """Round-3 finding 2: a present workspace's package volume goes with its teardown."""

    VOLUME = PROJECT + "_node-modules"

    def setUp(self):
        super().setUp()
        labels = {"com.docker.compose.project": PROJECT, "com.docker.compose.volume": "node-modules"}
        self.block["volumes"] = [{"name": self.VOLUME, "size_bytes": 10, "mounted_running": False}]
        real = self.runner.__call__
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.old))

        def run(argv, timeout):
            if argv == ["docker", "volume", "ls", "-q"]:
                return 0, routine_base.ANON + "\n" + self.VOLUME + "\n", ""
            if argv[:3] == ["docker", "volume", "inspect"] and self.VOLUME in argv:
                rows = [{"Name": self.VOLUME, "Labels": labels, "CreatedAt": old}]
                rows += json.loads(real(["docker", "volume", "inspect", routine_base.ANON], timeout)[1]) \
                    if routine_base.ANON in argv else []
                return 0, json.dumps(rows), ""
            return real(argv, timeout)

        self.env = replace(self.env, run=run)

    def test_the_volume_is_never_a_standalone_candidate(self):
        result = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        self.assertEqual([row["kind"] for row in result.probe_candidates], ["worktree"])
        kept = {row["locator"]: row["reason"] for row in result.probe_data.get("skipped") or ()}
        self.assertEqual(kept[self.VOLUME], "owned_by_present_workspace")

    def test_a_pinned_network_keeps_the_workspace_and_its_volume(self):
        ev.write_pins(self.env.store_root, {f"network:{NID}": {"pinned_at": "t"}})
        self.run_once()
        self.assertEqual(self.host.reclaimed, [])

    def test_the_probe_revalidation_refuses_it_while_the_checkout_is_on_disk(self):
        item = {"seq": 1, "kind": "volume", "locator": self.VOLUME, "display_name": self.VOLUME,
                "class": "VOLUME", "reason": "workspace_scoped_volume", "bytes": 10}
        planned = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        check = keepset.probe_revalidator(
            self.env, deadline=time.monotonic() + 60, policy=self.policy(),
            volume_evidence=keepset.package_volume_evidence(planned.docker))
        self.assertEqual(check(item), "owned_by_present_workspace")

    def test_the_legacy_selection_is_unchanged(self):
        from sandbox.resources import reclaim as tier_policy

        inventory = {"entries": [{"name": "x-workspace-1", "path": "/d/x-workspace-1",
                                  "is_workspace": True, "size_bytes": 1, "size_state": "measured",
                                  "mtime": 0, "containers": []}],
                     "volumes": [{"name": "sandbox-x-workspace-1_node-modules", "size_bytes": 1}],
                     "engine_complete": True, "deployment_inventory_complete": True}
        legacy = tier_policy.tier_candidates(inventory, "all", now=10 * 86400)
        keep = tier_policy.tier_candidates(inventory, "all", now=10 * 86400,
                                           keep_set=tier_policy.KeepSetContext())
        name = "sandbox-x-workspace-1_node-modules"
        self.assertEqual(sorted((c.kind, c.locator) for c in legacy.candidates),
                         [("volume", name), ("worktree", "/d/x-workspace-1")])
        # Keep-set mode: the workspace stays a candidate, its volume does not.
        self.assertEqual([(c.kind, c.locator) for c in keep.candidates],
                         [("worktree", "/d/x-workspace-1")])
        self.assertIn({"kind": "volume", "locator": name, "display_name": name, "class": "VOLUME",
                       "reason": "owned_by_present_workspace", "bytes": 1}, list(keep.skipped))


class OrphanVolumeEvidence(PackageVolumeHost):
    """Round-3 finding 2: idleness and creation evidence bind an orphan volume."""

    def test_a_volume_created_again_since_the_plan_is_changed(self):
        planned = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        evidence = keepset.package_volume_evidence(planned.docker)
        self.created = "2026-02-01T00:00:00Z"
        check = keepset.probe_revalidator(self.env, deadline=time.monotonic() + 60,
                                          policy=self.policy(), volume_evidence=evidence)
        self.assertEqual(check(self.item()), "changed")
        self.created = "2026-01-01T00:00:00Z"
        self.mountpoint = "/elsewhere/_data"
        self.assertEqual(check(self.item()), "changed")

    def test_a_recent_or_unknown_creation_or_recent_data_is_kept(self):
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        for arrange, reason in ((lambda: setattr(self, "created", recent), "recent"),
                                (lambda: setattr(self, "created", ""), "activity_unknown"),
                                (lambda: setattr(self, "data_mtime", time.time() - 60), "recent")):
            with self.subTest(reason=reason):
                self.created, self.data_mtime = "2026-01-01T00:00:00Z", None
                arrange()
                volumes, kept = self.planned_volume()
                self.assertEqual((volumes, kept), ([], reason))
                self.assertEqual(self.revalidate(self.item())[0], reason)

    def test_without_planned_evidence_it_is_changed(self):
        check = keepset.probe_revalidator(self.env, deadline=time.monotonic() + 60,
                                          policy=self.policy())
        self.assertEqual(check(self.item()), "changed")

    def test_an_approval_binds_to_the_volume_evidence(self):
        planned = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        first = keepset._approval_digest(self.item(), planned.docker)
        self.created = "2026-02-01T00:00:00Z"
        again = keepset.plan_keepset(self.service(), self.policy(), self.env, budget_seconds=60)
        self.assertNotEqual(keepset._approval_digest(self.item(), again.docker), first)


class TmpRemoval(apply_base.Harness):
    """Round-3 finding 3: /tmp items are removed by descriptor, never into a mount."""

    make = apply_base.Tmp.make

    def item_with_sub(self, name="build"):
        item = self.make(name)
        (Path(item.locator) / "sub").mkdir()
        (Path(item.locator) / "sub" / "g").write_text("g")
        os.utime(Path(item.locator), (apply_base.OLD, apply_base.OLD))
        info = Path(item.locator).lstat()
        return replace(item, digest=evidence_digest(info.st_ino, apply_base.OLD, info.st_uid))

    def test_a_mount_below_the_item_keeps_it(self):
        item = self.item_with_sub()
        mounts = apply_base.FakeDocker(mounts=(0, f"/\n{os.path.realpath(item.locator)}/sub\n", ""))
        outcome = self.apply([item], mounts)["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "mount"))
        self.assertTrue(Path(item.locator, "sub", "g").exists())

    def test_a_same_filesystem_bind_mount_inside_is_never_entered(self):
        item = self.item_with_sub()
        point = self.dir.parent / (self.dir.name + "-bindpoint")
        os.symlink(Path(item.locator) / "sub", point)
        self.addCleanup(os.unlink, point)
        outcome = self.apply([item], apply_base.FakeDocker(mounts=(0, f"/\n{point}\n", "")))["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "mount_inside_tmp_item"))
        self.assertTrue(Path(item.locator, "sub", "g").exists())

    def test_an_unreadable_mount_table_stops_the_run_before_removal(self):
        item = self.make("build")
        # A failed read, or an empty table (a host always has its root).
        for answer in ((1, "", ""), (0, "", "")):
            with self.subTest(answer=answer):
                result = self.apply([item], apply_base.FakeDocker(mounts=answer))
                self.assertEqual(result["stopped"], "mount_table")
                self.assertEqual(result["outcomes"][0]["reason"], "stopped_mount_table")
                self.assertTrue(Path(item.locator, "f").exists())

    def test_an_item_replaced_after_revalidation_is_not_removed(self):
        item = self.make("build")
        victim = _victim(self.dir)
        real = self.revalidator(apply_base.FakeDocker())

        def swap(current):
            reason = real(current)
            path = Path(current.locator)
            path.rename(path.with_name("build.moved"))
            os.symlink(victim / "old", path)
            return reason

        result = ap.apply_items([item], run_id="r1", manifest=self.manifest, revalidate=swap,
                                run=apply_base.FakeDocker(), policy=apply_base.POLICY,
                                deadline=time.monotonic() + 60)
        outcome = result["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "changed"))
        self.assertEqual((victim / "old" / "keep").read_text(), "precious")
        self.assertTrue(Path(item.locator).is_symlink())

    def test_an_item_without_its_planned_identity_is_changed(self):
        item = replace(self.make("build"), extra={})
        outcome = self.apply([item], apply_base.FakeDocker())["outcomes"][0]
        self.assertEqual(outcome["reason"], "changed")
        self.assertTrue(Path(item.locator).exists())


class ProbeRemoval(unittest.TestCase):
    """Round-3 finding 3: the host probe checks mounts and walks by descriptor."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.deploy = self.home / "deploy-src"
        self.path = self.deploy / WS
        (self.path / "sub").mkdir(parents=True)
        (self.path / "sub" / "f").write_text("keep")
        self.sub = os.path.realpath(self.path / "sub")

    def run_probe(self, mounts, *, teardown=None, run=None, candidate=None, **scope_extra):
        runtime = self.home / "runtime"
        request = {"action": "reclaim", "run_id": "a" * 32, "budget_seconds": 30,
                   "candidates": [candidate or {"seq": 1, "kind": "worktree", "locator": str(self.path),
                                                "reason": "orphan", "remove_containers": []}]}
        source = remote._program(request).split("\nACTIONS = {", 1)[0]
        scope = {}
        exec(source, scope)  # noqa: S102 -- the shipped probe body, as the host runs it
        self.teardown = teardown or mock.Mock(return_value={"ok": True})
        scope.update(HOME=self.home, HOME_AS_GIVEN=str(self.home), DEPLOY=self.deploy, RUNTIME=runtime,
                     DELETION_DIR=runtime / "deletions", hosted_site_names=lambda: set(),
                     reconcile_after_removal=lambda *a: {}, run=run or (lambda *a: (0, "", "")),
                     read_mount_points=mounts, teardown_workspace_stack=self.teardown,
                     **scope_extra)
        with mock.patch("sandbox.jobs.registry.read_resource_index", return_value={"jobs": []}):
            result = scope["reclaim_run"]()
        lines = [json.loads(line) for line in
                 (runtime / "deletions" / ("a" * 32 + ".jsonl")).read_text().splitlines()]
        return result["outcomes"][0], lines

    def test_a_mount_inside_the_checkout_refuses_before_teardown(self):
        for mounts, reason in (((lambda: ["/", self.sub]), "mount_inside_target"),
                               ((lambda: None), "mount_table_unreadable")):
            with self.subTest(reason=reason):
                outcome, lines = self.run_probe(mounts)
                self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", reason))
                self.teardown.assert_not_called()
                self.assertFalse(any(line.get("phase") == "intent" for line in lines))
                self.assertTrue((self.path / "sub" / "f").exists())

    def test_a_mount_that_appears_during_teardown_is_never_entered(self):
        tables = iter((["/"], ["/", self.sub]))
        outcome, _lines = self.run_probe(lambda: next(tables))
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "mount_inside_target"))
        self.teardown.assert_called_once()
        self.assertTrue((self.path / "sub" / "f").exists())

    def test_a_mounted_parent_refuses_before_teardown(self):
        outcome, _lines = self.run_probe(lambda: ["/", os.path.realpath(self.deploy)])
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "mount_inside_target"))
        self.teardown.assert_not_called()
        self.assertTrue((self.path / "sub" / "f").exists())

    def test_descriptor_mount_id_detects_a_mount_missing_from_the_snapshot(self):
        from sandbox.resources.workspace_teardown import remove_tree_nofollow

        deploy_inode = self.deploy.stat().st_ino
        result = remove_tree_nofollow(self.home, ["deploy-src", WS], None, ["/"],
                                      mount_id=lambda fd: 2 if os.fstat(fd).st_ino == deploy_inode else 1)
        self.assertEqual(result, "mount")
        self.assertTrue((self.path / "sub" / "f").exists())

    def test_a_same_filesystem_bind_mount_of_an_intermediate_directory_is_never_entered(self):
        from sandbox.resources.workspace_teardown import remove_tree_nofollow

        # A mount point elsewhere whose root is deploy-src itself: deploy-src
        # is not in the table by path, but stats as that mount's root.
        point = self.home / "bindparent"
        os.symlink(self.deploy, point)
        result = remove_tree_nofollow(self.home, ["deploy-src", WS], None, ["/", str(point)],
                                      mount_id=lambda fd: 1)
        self.assertEqual(result, "mount")
        self.assertTrue((self.path / "sub" / "f").exists())

    def test_a_same_filesystem_bind_mount_inside_is_never_entered(self):
        point = self.home / "bindpoint"
        os.symlink(self.path / "sub", point)
        outcome, _lines = self.run_probe(lambda: ["/", str(point)])
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "mount_inside_target"))
        self.assertTrue((self.path / "sub" / "f").exists())

    def test_a_checkout_replaced_during_teardown_is_not_removed(self):
        def replace_checkout(*_args, **_kwargs):
            self.path.rename(self.path.with_name(WS + ".moved"))
            self.path.mkdir()
            (self.path / "new").write_text("new")
            return {"ok": True}

        outcome, _lines = self.run_probe(lambda: ["/"], teardown=mock.Mock(side_effect=replace_checkout))
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "candidate_replaced"))
        self.assertTrue((self.path / "new").exists())

    def test_a_checkout_created_during_teardown_is_not_removed(self):
        self.path.rename(self.path.with_name(WS + ".moved"))

        def create_checkout(*_args, **_kwargs):
            self.path.mkdir()
            (self.path / "new").write_text("new")
            return {"ok": True}

        outcome, _lines = self.run_probe(lambda: ["/"], teardown=mock.Mock(side_effect=create_checkout))
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "candidate_replaced"))
        self.assertTrue((self.path / "new").exists())

    def test_an_empty_replacement_created_during_the_walk_is_not_removed(self):
        from sandbox.resources.workspace_teardown import remove_tree_nofollow

        identity = self.path.lstat()
        original = os.scandir
        moved = self.path.with_name(WS + ".moved")

        def scandir(directory):
            if isinstance(directory, int) and os.fstat(directory).st_ino == identity.st_ino and not moved.exists():
                self.path.rename(moved)
                self.path.mkdir()
            return original(directory)

        with mock.patch.object(os, "scandir", side_effect=scandir):
            result = remove_tree_nofollow(self.home, ["deploy-src", WS],
                                          (identity.st_dev, identity.st_ino), ["/"])
        self.assertEqual(result, "changed")
        self.assertTrue(self.path.is_dir())

    def test_a_legacy_volume_request_keeps_a_new_owner(self):
        owner = self.deploy / "gone-workspace-9"
        owner.mkdir()
        run = mock.Mock(return_value=(0, "", ""))
        outcome, _lines = self.run_probe(lambda: ["/"], run=run, candidate={
            "seq": 1, "kind": "volume", "locator": PKG, "reason": "workspace_scoped_volume_orphaned"})
        self.assertEqual(outcome["reason"], "owned_by_present_workspace")
        self.assertFalse(any(call.args[0][:3] == ["docker", "volume", "rm"]
                             for call in run.call_args_list))

    def test_orphan_volume_is_rechecked_before_removal(self):
        volume = {"Name": PKG, "Labels": {"com.docker.compose.volume": "node-modules"},
                  "CreatedAt": "2026-01-01T00:00:00Z", "Mountpoint": "/volumes/pkg"}
        candidate = {"seq": 1, "kind": "volume", "locator": PKG, "reason": "orphan",
                     "stop_containers": [CID], "expected_volume": {
                         "created_at": volume["CreatedAt"], "labels": volume["Labels"],
                         "mountpoint": volume["Mountpoint"], "data_mtime": 123,
                         "require_owner_absent": True}}
        owner = self.deploy / "gone-workspace-9"
        for change, reason in (("replacement", "changed"), ("mtime", "changed"),
                               ("attached", "container_use"), ("owner", "owned_by_present_workspace"),
                               ("none", "removed")):
            with self.subTest(change=change):
                calls = []

                def run(argv, _timeout):
                    calls.append(argv)
                    if argv[:3] == ["docker", "volume", "inspect"]:
                        return 0, json.dumps([{**volume, **({"CreatedAt": "different"}
                                                            if change == "replacement" else {})}]), ""
                    if argv[:3] == ["sudo", "-n", "stat"]:
                        return 0, "124" if change == "mtime" else "123", ""
                    if argv[:2] == ["docker", "ps"]:
                        if change == "owner":
                            owner.mkdir()
                        return 0, CID if change == "attached" else "", ""
                    return 0, "", ""

                outcome, _lines = self.run_probe(lambda: ["/"], run=run, candidate=candidate)
                self.assertEqual(outcome["reason"], reason)
                self.assertEqual(["docker", "volume", "rm", PKG] in calls, reason == "removed")
                self.assertNotIn(["docker", "stop", "-t", "5", CID], calls)
                if owner.exists():
                    owner.rmdir()

    def test_a_permission_failure_retries_the_same_walk_never_rm(self):
        calls = []

        def run(argv, timeout):
            calls.append(list(argv))
            return 3, "", ""

        def denied(*_args, **_kwargs):
            raise PermissionError("root-owned")

        info = self.path.lstat()
        outcome, _lines = self.run_probe(lambda: ["/"], run=run, remove_tree_nofollow=denied)
        sudo = [call for call in calls if call[:2] == ["sudo", "-n"]]
        self.assertEqual(len(sudo), 1)
        self.assertEqual(sudo[0][2:5], ["python3", "-I", "-c"])
        self.assertNotIn("rm", sudo[0])
        self.assertEqual(json.loads(sudo[0][-1]), {
            "root": str(self.home).rstrip("/"), "components": ["deploy-src", WS],
            "expected": [info.st_dev, info.st_ino]})
        compile(sudo[0][5], "remover", "exec")
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "mount_inside_target"))
        self.assertTrue(outcome["elevated"])

    def test_an_idle_checkout_is_removed(self):
        outcome, _lines = self.run_probe(lambda: ["/"])
        self.assertEqual((outcome["status"], outcome["reason"]), ("removed", "removed"))
        self.assertFalse(self.path.exists())

    def test_failed_stack_teardown_keeps_the_checkout(self):
        outcome, _lines = self.run_probe(lambda: ["/"], teardown=mock.Mock(return_value={"ok": False}))
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "stack_teardown_incomplete"))
        self.assertTrue((self.path / "sub" / "f").exists())

    def test_unreadable_container_list_reports_evidence_loss(self):
        teardown = mock.Mock(return_value={"ok": False, "failures": ["list_volumes_failed:project"]})
        outcome, _lines = self.run_probe(lambda: ["/"], teardown=teardown)
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "container_evidence_unreadable"))
        self.assertTrue((self.path / "sub" / "f").exists())


class MalformedProbeRows(ProbeHost):
    """Round-3 finding 4: every probe outcome row is validated."""

    def answer_second_with_rows(self, make_rows):
        def reclaim(candidates, **kwargs):
            if self.host.batches:
                self.host.batches.append([item["locator"] for item in candidates])
                return {"ok": True, "run_id": kwargs.get("run_id"), "manifest_path": "x",
                        "outcomes": make_rows(candidates[0]), "budget_exhausted": False}
            return self.original(candidates, **kwargs)

        self.host.reclaim = reclaim

    def test_a_malformed_row_stops_the_run(self):
        def full(item, **changes):
            return [{"seq": item["seq"], "locator": item["locator"], "status": "removed",
                     "reason": "removed", "bytes": 0, **changes}]

        shapes = {
            "seq_only": lambda item: [{"seq": item["seq"]}],
            "other_locator": lambda item: full(item, locator="/elsewhere"),
            "unknown_status": lambda item: full(item, status="gone"),
            "array_status": lambda item: full(item, status=[]),
            "float_seq": lambda item: full(item, seq=float(item["seq"])),
            "empty_reason": lambda item: full(item, reason=""),
            "negative_bytes": lambda item: full(item, bytes=-1),
        }
        for name, rows in shapes.items():
            with self.subTest(shape=name):
                self.host.batches.clear()
                self.host.reclaimed.clear()
                self.runner.calls.clear()
                self.answer_second_with_rows(rows)
                payload = self.run_once()
                self.assertEqual(len(self.host.batches), 2)
                self.assert_stopped_partial(payload["run"])

    def test_probe_mount_evidence_loss_stops_after_the_previous_success(self):
        self.answer_second_with_rows(lambda item: [{
            "seq": item["seq"], "locator": item["locator"], "status": "failed",
            "reason": "mount_table_unreadable", "bytes": 0}])
        payload = self.run_once()
        applied = payload["run"]["keep_set"]["applied"]
        self.assertEqual((applied["stopped"], applied["probe_status"]), ("mount_table", "partial"))
        self.assertEqual(payload["run"]["removed"], 1)
        self.assertTrue((self.tmp / "old-build").exists())
        self.assertEqual(self.runner.removals(), [])

    def test_the_row_rule(self):
        from sandbox.resources.reclaim_service import _probe_outcome_valid

        item = {"seq": 3, "locator": "/d/x"}
        good = {"seq": 3, "locator": "/d/x", "status": "already_absent", "reason": "already_absent",
                "bytes": None}
        self.assertTrue(_probe_outcome_valid(good, item))
        for bad in ({"seq": 3}, {**good, "seq": True}, {**good, "seq": 4}, {**good, "locator": None},
                    {**good, "status": None}, {**good, "reason": None}, {**good, "bytes": "1"},
                    {**good, "bytes": False}, ["seq", 3]):
            self.assertFalse(_probe_outcome_valid(bad, item), bad)


class InvalidRecordRelease(unittest.TestCase):
    """Round-3 finding 5: a conditional release never drops an invalid record."""

    setUp = ReleaseComparesTheCopy.setUp
    release = ReleaseComparesTheCopy.release

    def corrupt(self):
        path = self.lifetime.hs.Store(self.home).path(self.project)
        path.write_text("{not json")
        return path

    def test_a_conditional_release_refuses_an_invalid_record(self):
        path = self.corrupt()
        for expected in ("0000000a", ""):
            with self.subTest(expect_copy_id=expected):
                refused = self.release(expect_copy_id=expected)
                self.assertEqual(refused.get("code"), self.lifetime.hs.RECORD_INVALID)
                self.assertEqual(path.read_text(), "{not json")
                self.assertIn(self.project, self.lifetime.hs.Store(self.home).load()[1])
        # The unconditional, forced release still sets it aside.
        self.assertTrue(self.release()["result"]["released"])

if __name__ == "__main__":
    unittest.main()
