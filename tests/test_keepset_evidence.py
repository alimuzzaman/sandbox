"""Spec 090 host evidence: git materialization, /proc paths, /tmp, Docker, pins."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import tempfile
import subprocess
import time
import unittest
from unittest.mock import patch

from sandbox.resources.keepset import evidence as ev

HEAD = "1" * 40
OTHER = "2" * 40


class FakeGit:
    """Answers the git argv the collector sends; records every call."""

    def __init__(self, *, head=HEAD, refs=(("master", HEAD),), symbolic=None,
                 reflog=None, head_reflog="reset: moving to " + HEAD, stash=False, status=""):
        self.head, self.refs, self.symbolic = head, refs, symbolic
        self.reflog = reflog if reflog is not None else {}
        self.head_reflog, self.stash, self.status = head_reflog, stash, status
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        verb = argv[argv.index("-C") + 2:]
        if verb[:2] == ["rev-parse", "--verify"]:
            return 0, self.head + "\n", ""
        if verb[0] == "for-each-ref":
            return 0, "".join(f"{sha} refs/heads/{name}\n" for name, sha in self.refs), ""
        if verb[0] == "symbolic-ref":
            return (0, self.symbolic + "\n", "") if self.symbolic else (1, "", "")
        if verb[:2] == ["reflog", "show"] and verb[-1] == "HEAD":
            return 0, self.head_reflog + "\n", ""
        if verb[:2] == ["reflog", "show"]:
            return 0, self.reflog.get(verb[-1], "push") + "\n", ""
        if verb[:3] == ["rev-parse", "-q", "--verify"]:
            return (0, OTHER, "") if self.stash else (1, "", "")
        if verb[0] == "status":
            return 0, self.status, ""
        raise AssertionError(argv)


class GitState(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / ".git").mkdir()

    def test_detached_head_at_pushed_branch_tip_is_clean(self):
        fake = FakeGit()
        self.assertEqual(ev.git_state(self.root, fake), ("clean", "materialized_commit"))
        for argv in fake.calls:
            self.assertIn("--no-optional-locks", argv)
            self.assertIn("core.fsmonitor=false", argv)
        verbs = [c[c.index("-C") + 2:] for c in fake.calls]
        self.assertIn(["status", "--porcelain", "--untracked-files=normal"], verbs)
        self.assertFalse(any("-uno" in verb for verb in verbs))

    def test_untracked_files_are_uncommitted_work(self):
        # An idle checkout holding a new source file or a patch nobody added
        # is not clean: deleting it would lose that work.
        self.assertEqual(ev.git_state(self.root, FakeGit(status="?? patch.diff\n?? src/new.php\n")),
                         ("uncommitted", "untracked_files"))
        self.assertEqual(ev.git_state(self.root, FakeGit(status="?? new.php\n M a.php\n")),
                         ("uncommitted", "tracked_files_modified"))

    def test_immutable_source_branch_and_private_gitdir(self):
        shutil.rmtree(self.root / ".git")
        (self.root / ".git").write_text("gitdir: .sandbox-git-admin\n")
        fake = FakeGit(refs=((f"sandbox-source-{HEAD}", HEAD),), reflog={})
        self.assertEqual(ev.git_state(self.root, fake)[0], "clean")

    def test_local_commit_dirty_stash_and_reflog_commits(self):
        self.assertEqual(ev.git_state(self.root, FakeGit(head=OTHER)),
                         ("unpushed", "head_beyond_materialized_commit"))
        self.assertEqual(ev.git_state(self.root, FakeGit(status=" M a.php\n")),
                         ("uncommitted", "tracked_files_modified"))
        self.assertEqual(ev.git_state(self.root, FakeGit(stash=True)), ("unpushed", "stash_present"))
        self.assertEqual(ev.git_state(self.root, FakeGit(head_reflog="commit: wip")),
                         ("unpushed", "local_commits_in_reflog"))
        moved = FakeGit(symbolic="refs/heads/master", reflog={"refs/heads/master": "commit: x"})
        self.assertEqual(ev.git_state(self.root, moved)[0], "unpushed")

    def test_unverifiable(self):
        shutil.rmtree(self.root / ".git")
        self.assertEqual(ev.git_state(self.root, FakeGit())[0], "unverifiable")
        (self.root / ".git").mkdir()
        self.assertEqual(ev.git_state(self.root, FakeGit(refs=()))[0], "unverifiable")
        self.assertEqual(ev.git_state(self.root, lambda argv, t: (128, "", "fatal"))[0], "unverifiable")


class ProcessPaths(unittest.TestCase):
    def setUp(self):
        self.proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.proc, ignore_errors=True)

    def process(self, pid, cwd, fds=()):
        base = self.proc / str(pid)
        (base / "fd").mkdir(parents=True)
        os.symlink(cwd, base / "cwd")
        for index, target in enumerate(fds):
            os.symlink(target, base / "fd" / str(index))

    def test_deleted_cwd_spaces_sockets_and_ancestors(self):
        self.process(10, "/home/u/sandbox/deploy-src/runner-workspace-9 (deleted)",
                     fds=["/tmp/with space/file.txt", "socket:[1234]", "pipe:[5]", "anon_inode:[x]"])
        (self.proc / "net").mkdir()
        (self.proc / "net" / "unix").write_text(
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 1 /tmp/tmux-1000/default\n"
            "0000: 00000002 00000000 00010000 0001 01 2 @abstract\n")
        busy, complete, reason = ev.process_paths(self.proc, uid=os.getuid())
        self.assertTrue(complete)
        self.assertIsNone(reason)
        for path in ("/home/u/sandbox/deploy-src/runner-workspace-9", "/home/u/sandbox/deploy-src",
                     "/tmp/with space/file.txt", "/tmp/with space", "/tmp/tmux-1000"):
            self.assertIn(path, busy)
        self.assertFalse(any("(deleted)" in item or "socket:" in item for item in busy))
        self.assertNotIn("/", busy)

    def test_other_users_are_skipped_and_missing_proc_is_incomplete(self):
        self.process(11, "/x")
        self.assertIn("/x", ev.process_paths(self.proc, uid=os.getuid())[0])
        self.assertNotIn("/x", ev.process_paths(self.proc, uid=os.getuid() + 1)[0])
        self.assertEqual(ev.process_paths(self.proc / "absent")[1:], (False, "process_table_unreadable"))


    def test_every_users_processes_are_read_through_sudo_when_allowed(self):
        self.process(12, "/mine")
        calls = []

        def run(argv, timeout):
            calls.append(list(argv))
            if argv == ["sudo", "-n", "true"]:
                return 0, "", ""
            self.assertEqual(argv[:4], ["sudo", "-n", "find", os.path.normpath(str(self.proc))])
            self.assertNotIn("-delete", argv)
            return 1, "/srv/other/site\0/tmp/x (deleted)\0socket:[1]\0", "find: '/proc/9/fd': gone"

        busy, complete, _reason = ev.process_paths(self.proc, uid=os.getuid(), run=run)
        self.assertTrue(complete)
        for path in ("/mine", "/srv/other/site", "/srv/other", "/tmp/x"):
            self.assertIn(path, busy)
        self.assertFalse(any("socket:" in item for item in busy))
        self.assertEqual(len(calls), 2)

    def test_without_sudo_only_this_uids_processes_are_read(self):
        self.process(13, "/mine")
        denied = lambda argv, timeout: (1, "", "sudo: a password is required")  # noqa: E731
        busy, complete, _reason = ev.process_paths(self.proc, uid=os.getuid(), run=denied)
        self.assertTrue(complete)
        self.assertIn("/mine", busy)
        self.assertIsNone(ev.privileged_process_targets(denied, self.proc))
        failed = lambda argv, timeout: (0, "", "") if argv[-1] == "true" else (1, "", "boom")  # noqa: E731
        self.assertIsNone(ev.privileged_process_targets(failed, self.proc))


    def test_a_failed_or_timed_out_privileged_scan_is_incomplete(self):
        # sudo is allowed, so other users' processes must be read; a scan that
        # fails or runs out of time never passes as a complete process table.
        self.process(14, "/mine")
        timeouts = []

        def run(argv, timeout):
            timeouts.append(timeout)
            if argv == ["sudo", "-n", "true"]:
                return 0, "", ""
            return 124, "", ""

        busy, complete, reason = ev.process_paths(self.proc, uid=os.getuid(), run=run, timeout=7.5)
        self.assertFalse(complete)
        self.assertEqual(reason, "privileged_process_scan_failed")
        self.assertEqual(timeouts[-1], 7.5)
        self.assertEqual(ev.privileged_process_scan(run, self.proc, timeout=3.0), (None, False))
        denied = lambda argv, timeout: (1, "", "")  # noqa: E731
        self.assertEqual(ev.privileged_process_scan(denied, self.proc), (None, True))


class WorkspaceStack(unittest.TestCase):
    WS = "repo-workspace-0123456789ab"
    PROJECT = "sandbox-repo-workspace-0123456789ab"

    def engine(self, *, outside_user=False, outside_endpoint=False, fail=None):
        label = "label=com.docker.compose.project=" + self.PROJECT

        def run(argv, timeout):
            if fail and fail in argv:
                return 1, "", "Cannot connect"
            if argv[:3] == ["docker", "ps", "-a"] and "--format" in argv:
                return 0, f"{self.PROJECT}\nsandbox-host-site-prod\nother\n", ""
            if argv[:3] == ["docker", "volume", "ls"] and "--format" in argv:
                return 0, f"{self.PROJECT}\n", ""
            if argv == ["docker", "ps", "-aq", "--no-trunc", "--filter", label]:
                return 0, "c" * 64 + "\n", ""
            if argv[:3] == ["docker", "container", "inspect"]:
                return 0, json.dumps([{"Id": "c" * 64, "Name": "/web", "Config": {"Labels": {
                    "com.docker.compose.project": self.PROJECT}}, "State": {}, "Mounts": []}]), ""
            if argv == ["docker", "volume", "ls", "-q", "--filter", label]:
                return 0, self.PROJECT + "_db\n", ""
            if argv[:3] == ["docker", "volume", "inspect"]:
                return 0, json.dumps([{"Name": self.PROJECT + "_db", "Labels": {}}]), ""
            if argv == ["docker", "network", "ls", "-q", "--no-trunc", "--filter", label]:
                return 0, "n" * 64 + "\n", ""
            if argv[:3] == ["docker", "network", "inspect"]:
                endpoints = {"c" * 64: {}}
                if outside_endpoint:
                    endpoints["x" * 64] = {}
                return 0, json.dumps([{"Id": "n" * 64, "Name": self.PROJECT + "_default",
                                       "Containers": endpoints}]), ""
            if argv[:5] == ["docker", "ps", "-aq", "--no-trunc", "--filter"] and argv[5].startswith("volume="):
                return 0, "c" * 64 + ("\n" + "y" * 64 if outside_user else "") + "\n", ""
            raise AssertionError(argv)
        return run

    def test_every_member_is_listed_with_what_could_keep_it(self):
        stack = ev.workspace_stack(self.engine(), self.WS)
        self.assertEqual(stack["projects"], [self.PROJECT])
        self.assertEqual([row["id"] for row in stack["containers"]], ["c" * 64])
        self.assertEqual([row["name"] for row in stack["volumes"]], [self.PROJECT + "_db"])
        self.assertEqual([row["id"] for row in stack["networks"]], ["n" * 64])
        self.assertEqual(stack["volumes"][0]["outside_users"], [])
        self.assertEqual(stack["networks"][0]["outside_endpoints"], [])
        shared = ev.workspace_stack(self.engine(outside_user=True, outside_endpoint=True), self.WS)
        self.assertEqual(shared["volumes"][0]["outside_users"], ["y" * 64])
        self.assertEqual(shared["networks"][0]["outside_endpoints"], ["x" * 64])

    def test_unreadable_engine_and_non_workspaces(self):
        self.assertIsNone(ev.workspace_stack(self.engine(fail="network"), self.WS))
        self.assertEqual(ev.workspace_stack(self.engine(), "plain-checkout")["containers"], [])


class TmpItems(unittest.TestCase):
    def test_lists_owned_children_with_activity_and_kind(self):
        root = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "dir" / "sub").mkdir(parents=True)
        (root / "dir" / "sub" / "f").write_text("x" * 100)
        os.utime(root / "dir" / "sub" / "f", (1000, 1000))
        os.utime(root / "dir" / "sub", (900, 900))
        os.utime(root / "dir", (800, 800))
        os.symlink("/etc", root / "link")
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(root / "s"))
        result = ev.tmp_items(root, uid=os.getuid())
        rows = {item["name"]: item for item in result["items"]}
        self.assertTrue(result["complete"])
        self.assertEqual(rows["dir"]["newest_mtime"], 1000)
        self.assertTrue(rows["dir"]["walk_complete"])
        self.assertTrue(rows["link"]["symlink"])
        self.assertTrue(rows["s"]["special"])
        self.assertEqual(ev.tmp_items(root, uid=os.getuid() + 1)["items"], [])

    def test_activity_mtime_ignores_git(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / ".git").mkdir()
        (root / "src").mkdir()
        os.utime(root / "src", (500, 500))
        os.utime(root / ".git", (9000, 9000))
        self.assertEqual(ev.activity_mtime(root), 500)


class DockerObjects(unittest.TestCase):
    def runner(self, *, fail=None, df_verbose=None):
        anon = "a" * 64
        listings = {
            ("ps", "-aq", "--no-trunc"): "c1\n",
            ("volume", "ls", "-q"): f"{anon}\nnamed\n",
            ("image", "ls", "-aq", "--no-trunc"): "sha256:i1\nsha256:i1\n",
        }
        inspect = {
            "container": [{"Id": "c1", "Name": "/web", "State": {"Running": False, "Status": "exited"},
                           "Image": "sha256:i1", "Config": {"Image": "app:1", "Labels": {"l": "v"}},
                           "Mounts": [{"Type": "volume", "Name": anon}]}],
            "volume": [{"Name": anon, "Labels": {"com.docker.volume.anonymous": ""},
                        "CreatedAt": "2026-11-01T10:00:00Z", "Mountpoint": "/m"},
                       {"Name": "named", "Labels": None, "CreatedAt": "2026-11-01T10:00:00+01:00"}],
            "image": [{"Id": "sha256:i1", "RepoTags": ["app:1"], "Created": "2026-11-01T10:00:00.123456789Z",
                       "Size": 50, "Config": {"Labels": None}}],
        }
        calls = []

        def run(argv, timeout):
            calls.append(list(argv))
            if fail and fail in argv:
                return 1, "", "Cannot connect to the Docker daemon"
            args = tuple(argv[1:])
            if args in listings:
                return 0, listings[args], ""
            if len(argv) > 2 and argv[2] == "inspect":
                return 0, json.dumps(inspect[argv[1]]), ""
            if argv[:4] == ["docker", "system", "df", "--format"]:
                return 0, json.dumps({"Type": "Build Cache", "Size": "28.1GB"}) + "\n" + json.dumps(
                    {"Type": "Images", "Size": "1.2GB", "Reclaimable": "1GB (80%)"}), ""
            if argv[:4] == ["docker", "system", "df", "-v"]:
                return (0, json.dumps(df_verbose), "") if df_verbose else (1, "", "unsupported")
            if argv[:2] == ["sudo", "-n"]:
                return 1, "", "a password is required"
            raise AssertionError(argv)

        return run, calls

    def test_collects_objects_and_marks_completeness(self):
        run, calls = self.runner(df_verbose={
            "Images": [{"Repository": "app", "Tag": "1", "UniqueSize": "7B"}],
            "Volumes": [{"Name": "a" * 64, "Size": "1kB"}],
            "BuildCache": [{"ID": "x", "Size": "1GB", "InUse": "false", "Shared": "true",
                            "LastUsedSince": "3 days ago", "CacheType": "regular"}]})
        result = ev.docker_objects(run, now=2_000_000_000, remote_only=False)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["images"]), 1)
        self.assertEqual(result["images"][0]["unique_bytes"], 7)
        self.assertEqual(result["containers"][0]["mounts"][0]["name"], "a" * 64)
        self.assertEqual(result["volumes"][0]["size_bytes"], 1000)
        self.assertIsNotNone(result["volumes"][1]["created_at"])
        self.assertEqual(result["totals"]["build_cache"], 28_100_000_000)
        record = result["build_cache"]["records"][0]
        self.assertTrue(record["shared"])
        self.assertAlmostEqual(record["last_used"], 2_000_000_000 - 3 * 86400)
        self.assertEqual(result["volume_mtimes"], "unavailable")
        self.assertFalse(any(arg in ("-f", "--force", "rm", "prune") for argv in calls for arg in argv))

    def test_engine_failure_and_remote_only(self):
        run, _ = self.runner(fail="ps")
        self.assertEqual(ev.docker_objects(run, remote_only=False),
                         {"complete": False, "reason": "container_engine_unavailable"})
        self.assertEqual(ev.docker_objects(run, remote_only=True)["reason"], "local_runtime_remote_only")

    def test_sizes_are_optional(self):
        run, _ = self.runner()
        result = ev.docker_objects(run, remote_only=False)
        self.assertTrue(result["complete"])
        self.assertFalse(result["build_cache"]["records_complete"])
        self.assertEqual(result["build_cache"]["total_bytes"], 28_100_000_000)


class Pins(unittest.TestCase):
    def test_round_trip_and_unsafe_file(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.assertEqual(ev.read_pins(root), ({}, True))
        ev.write_pins(root, {"lenzora-base": {"pinned_at": "t"}})
        self.assertEqual(ev.read_pins(root)[0], {"lenzora-base": {"pinned_at": "t"}})
        self.assertEqual(oct((root / "pins.json").stat().st_mode & 0o777), "0o600")
        (root / "pins.json").write_text("{not json")
        self.assertEqual(ev.read_pins(root), ({}, False))
        self.assertFalse(ev.valid_pin_name("../x"))
        self.assertTrue(ev.valid_pin_name("image:repo/app:1"))


class SafetyRecords(unittest.TestCase):
    def test_leases_and_hosted_records(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        self.assertTrue(ev.lease_records_readable(home))
        self.assertTrue(ev.hosted_registry_readable(home))
        leases = home / "runtime" / "resources" / "leases"
        leases.mkdir(parents=True)
        (leases / "a.json").write_text(json.dumps({"name": "a"}))
        self.assertTrue(ev.lease_records_readable(home))
        (leases / "b.json").write_text("{")
        self.assertFalse(ev.lease_records_readable(home))
        compose = home / "deploy-src" / "hosts" / "site"
        compose.mkdir(parents=True)
        (compose / "compose.yml").write_text("services:\n  web:\n    image: wordpress:6.5-php8.2  # pin\n")
        refs, complete = ev.hosted_image_refs(home)
        self.assertTrue(complete)
        self.assertEqual(refs, frozenset({"wordpress:6.5-php8.2"}))


class HostedSources(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def test_sources_are_direct_children_with_activity(self):
        self.assertEqual(ev.hosted_sources(self.home), {"complete": True, "items": []})
        root = self.home / "deploy-src" / "hosts"
        (root / "site" / "wp").mkdir(parents=True)
        (root / "site" / "wp" / "f").write_text("x")
        os.utime(root / "site" / "wp" / "f", (1000, 1000))
        os.utime(root / "site" / "wp", (900, 900))
        os.utime(root / "site", (900, 900))
        os.symlink(root / "site", root / "link")
        items = {item["name"]: item for item in ev.hosted_sources(self.home)["items"]}
        self.assertEqual(set(items), {"site", "link"})
        self.assertEqual(items["site"]["newest_mtime"], 1000)
        self.assertTrue(items["site"]["is_dir"] and items["site"]["walk_complete"])
        self.assertTrue(items["link"]["symlink"])
        self.assertIsNone(ev.hosted_source_state(root / "absent", deadline=time.monotonic() + 5))

    def test_a_symlinked_deploy_src_or_hosts_is_never_listed(self):
        elsewhere = self.home / "elsewhere"
        (elsewhere / "hosts" / "victim").mkdir(parents=True)
        os.symlink(elsewhere, self.home / "deploy-src")
        listed = ev.hosted_sources(self.home)
        self.assertEqual((listed["complete"], listed["items"]), (False, []))
        self.assertEqual(ev.hosted_source_path_safe(self.home, self.home / "deploy-src" / "hosts" / "victim"),
                         "unsafe_path")
        (self.home / "deploy-src").unlink()
        (self.home / "deploy-src").mkdir()
        os.symlink(elsewhere / "hosts", self.home / "deploy-src" / "hosts")
        self.assertFalse(ev.hosted_sources(self.home)["complete"])
        self.assertEqual(ev.hosted_source_path_safe(self.home, self.home / "deploy-src" / "hosts" / "victim"),
                         "unsafe_path")
        (self.home / "deploy-src" / "hosts").unlink()
        (self.home / "deploy-src" / "hosts" / "site").mkdir(parents=True)
        self.assertIsNone(ev.hosted_source_path_safe(self.home, self.home / "deploy-src" / "hosts" / "site"))
        os.symlink(elsewhere / "hosts" / "victim", self.home / "deploy-src" / "hosts" / "leaf")
        self.assertEqual(ev.hosted_source_path_safe(self.home, self.home / "deploy-src" / "hosts" / "leaf"),
                         "unsafe_path")

    def test_mount_table_reads_nested_mounts(self):
        table = "/\n/srv/home/deploy-src/hosts/site/wp/uploads\n/srv/with\\x20space\n"
        run = lambda argv, timeout: (0, table, "")  # noqa: E731
        self.assertTrue(ev.mounted_within(run, "/srv/home/deploy-src/hosts/site"))
        self.assertFalse(ev.mounted_within(run, "/srv/home/deploy-src/hosts/other"))
        self.assertTrue(ev.mounted_within(run, "/srv/with space"))
        self.assertIsNone(ev.mounted_within(lambda argv, timeout: (1, "", "no findmnt"), "/x"))

    def test_references_come_from_every_sandbox_record(self):
        from sandbox.hosting.lifetime import hoststore as hs
        from tests.test_target_lifetime import _write_record, stack_record

        self.assertEqual(ev.hosted_references(self.home)["projects"], {})
        (self.home / "runtime" / "hosts" / "runtime-site").mkdir(parents=True)
        _write_record(self.home, stack_record("live"))
        _write_record(self.home, stack_record("gone", state="reaped", reap_run={
            "run_id": "r0", "started_at": hs.to_rfc3339(1), "reason": "expired",
            "finished_at": hs.to_rfc3339(2), "dns_left": False}))
        records = hs.Store(self.home).root
        (records / "sandbox-host-broken-sandbox.json").write_text("{")
        stacks = self.home / "runtime" / "stacks"
        stacks.mkdir(parents=True)
        (stacks / "registry.json").write_text(json.dumps({"version": 1, "stacks": {
            "box/demo": {"project": "stacked"}}}))
        (self.home / "runtime" / "hosts.json").write_text(json.dumps({"version": 1, "hosts": {
            "box/managed/production": {}}}))
        guard = self.home / ".sandbox"
        guard.mkdir()
        (guard / "host-apply-applying-sandbox.lease").write_text("")
        (guard / "host-source-applying.lock").write_text("")
        refs = ev.hosted_references(self.home)
        self.assertTrue(refs["complete"], refs)
        self.assertEqual(refs["projects"], {"runtime-site": "hosted_runtime", "hub-live": "lifetime_record",
                                            "stacked": "stack_record", "managed": "host_state"})
        self.assertEqual(refs["invalid_records"], ["sandbox-host-broken-sandbox"])
        self.assertEqual(refs["leases"], ["host-apply-applying-sandbox.lease"])
        self.assertIsNone(refs["all"])
        leases = self.home / "runtime" / "resources" / "leases"
        leases.mkdir(parents=True)
        (leases / "hosts.json").write_text("{}")
        self.assertEqual(ev.hosted_references(self.home)["all"], "leased")

    def test_an_unreadable_record_makes_the_answer_incomplete(self):
        stacks = self.home / "runtime" / "stacks"
        stacks.mkdir(parents=True)
        (stacks / "registry.json").write_text("{")
        self.assertEqual(ev.hosted_references(self.home)["reason"], "stack_registry_unreadable")
        (stacks / "registry.json").unlink()
        (self.home / "runtime" / "hosts.json").write_text("[]")
        self.assertEqual(ev.hosted_references(self.home)["reason"], "host_state_unreadable")
        (self.home / "runtime" / "hosts.json").unlink()
        (self.home / "runtime" / "hosts").write_text("not a directory")
        refs = ev.hosted_references(self.home)
        self.assertEqual((refs["complete"], refs["reason"]), (False, "hosted_runtime_unreadable"))


class BoundedMeasurement(unittest.TestCase):
    """A size measurement ends in time, a root one included."""

    def sent(self, argv, *, tool):
        with patch.object(ev.shutil, "which", return_value=tool), patch.object(
                ev.subprocess, "run", return_value=subprocess.CompletedProcess(argv, 0, "", "")) as run:
            ev.default_run(argv, 20.7)
        return run.call_args.args[0], run.call_args.kwargs["timeout"]

    def test_a_root_command_is_bounded_inside_sudo_where_it_can_be_stopped(self):
        # This uid cannot signal a root child, and subprocess.run then waits for it.
        argv, limit = self.sent(["sudo", "-n", "du", "/x"], tool="/usr/bin/timeout")
        self.assertEqual(argv, ["sudo", "-n", "/usr/bin/timeout", "-k", "1", "20", "du", "/x"])
        self.assertGreater(limit, 21, "the inner bound and its kill come first")

    def test_other_commands_and_hosts_without_the_tool_are_unchanged(self):
        self.assertEqual(self.sent(["du", "/x"], tool="/usr/bin/timeout"), (["du", "/x"], 20.7))
        self.assertEqual(self.sent(["sudo", "-n", "du", "/x"], tool=None), (["sudo", "-n", "du", "/x"], 20.7))

    def measure(self, budget, *, slow):
        """Sizes on a fake clock; a path in ``slow`` uses all the time it is given."""
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "homes").mkdir()
        (home / "user").mkdir()
        clock, calls = [0.0], []

        def run(argv, timeout):
            calls.append((argv, timeout))
            if argv[-1] in slow:
                clock[0] += timeout
                return 124, "", "timed out"
            if argv[-1] == "/var/lib/docker":
                return 0, "40\t/var/lib/docker/containers\n100\t/var/lib/docker\n", ""
            return 0, f"7\t{argv[-1]}\n", ""

        with patch.object(ev.time, "monotonic", side_effect=lambda: clock[0]):
            sizes = ev.attribution_sizes(run, sandbox_home=home, user_home=home / "user",
                                         homes_root=home / "homes", privileged=True, budget_seconds=budget)
        return sizes, clock[0], [argv[-1] for argv, _ in calls]

    def test_measuring_never_takes_more_than_the_time_left(self):
        sizes, spent, _paths = self.measure(30, slow=("/var/lib/docker", "/var/lib/containerd"))
        self.assertLessEqual(spent, 30)
        self.assertIsNone(sizes["docker_root"])
        self.assertEqual(sizes["unreadable"]["containerd_root"], "measurement budget exhausted")

    def test_the_docker_root_is_walked_once(self):
        sizes, _spent, paths = self.measure(300, slow=())
        self.assertEqual((sizes["docker_root"], sizes["container_logs"], sizes["containerd_root"]),
                         (100 * 1024, 40 * 1024, 7 * 1024))
        self.assertEqual([path for path in paths if path.startswith("/var/lib/docker")], ["/var/lib/docker"])


if __name__ == "__main__":
    unittest.main()
