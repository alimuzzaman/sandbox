"""A remote job start builds its own source: no shared checkout, no wait, no retry."""
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.core import _remote
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.services.source_fingerprint import dirty_overlay_fingerprint
from sandbox.transports.job_deploy import own_start_ref
from sandbox.transports.remote_jobs import (
    RemoteJobTransport, RemoteJobTransportError, RemoteJobWorkspaceBusy)
from sandbox.workspaces import content, staged_source
from sandbox.workspaces.checkout import WorkspaceMaterializationError, _publish, plan_materialization

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = "-workspace-0123456789abcd"


def git(root, *argv, **options):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", "-C", str(root), *argv],
                          capture_output=True, text=True, check=True, **options).stdout.strip()


def tree(root):
    """Every file below the root with its bytes, except Git's own."""
    root = Path(root)
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*"))
            if path.is_file() and ".git" not in path.relative_to(root).parts}


class _Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.local, self.repository = self.root / "local", self.root / "home" / "deploy-src" / "app"
        for path in (self.local, self.repository):
            path.mkdir(parents=True)
            git(path, "init", "-q", "-b", "main")
        (self.local / "src").mkdir()
        self.commits = [self.commit(value) for value in ("one", "two")]
        self.rows = []
        self.enterContext(patch.object(content, "active_checkout_rows", lambda *_a, **_k: self.rows))

    def commit(self, value):
        (self.local / "who.txt").write_text(value)
        (self.local / "src" / f"{value}.txt").write_text(value)
        git(self.local, "add", ".")
        git(self.local, "commit", "-qm", value)
        return git(self.local, "rev-parse", "HEAD")

    def push(self, commit, ref=None):
        ref = ref or staged_source.new_start_ref()
        git(self.local, "push", "-q", str(self.repository), f"{commit}:{ref}")
        return ref

    def workspace(self, suffix=WORKSPACE):
        return self.repository.with_name("app" + suffix)

    def stage(self, commit, *, workspace=None, deleted=(), archive=b"", ref=None, **options):
        return staged_source.stage(
            self.repository, workspace or self.workspace(), commit=commit, deleted=list(deleted),
            archive=archive, overlay_digest=dirty_overlay_fingerprint(deleted, archive),
            ref=ref or self.push(commit), source_identity="sha256:" + "1" * 64, **options)

    def leftovers(self):
        return sorted(name for name in os.listdir(self.repository.parent)
                      if name.startswith(".app") and "admission" not in name)


class ReceiverTests(_Base):
    def test_workspace_is_the_commit_with_the_edits_and_the_shared_checkout_is_untouched(self):
        (self.repository / "work.txt").write_text("deployed")
        before = self.repository.stat()
        git(self.local, "checkout", "-q", self.commits[1])
        (self.local / "who.txt").write_text("edited")
        (self.local / "new.txt").write_text("new")
        (self.local / "src" / "one.txt").unlink()
        overlay = _remote.snapshot_dirty_overlay(self.local, *_remote.capture_uncommitted(self.local))
        measured = self.stage(self.commits[1], deleted=overlay["deleted"], archive=overlay["archive"])
        self.assertEqual(tree(self.workspace()), {"who.txt": b"edited", "new.txt": b"new", "src/two.txt": b"two"})
        self.assertEqual(measured, content.content_digest(self.workspace(), expected_commit=self.commits[1]))
        self.assertEqual(git(self.workspace(), "log", "--format=%s"), "two\none")
        after = self.repository.stat()
        self.assertEqual((tree(self.repository), after.st_mtime_ns), ({"work.txt": b"deployed"}, before.st_mtime_ns))
        self.assertEqual(self.leftovers(), [])

    def test_a_tracked_directory_replaced_by_a_file_is_an_ordinary_edit(self):
        (self.local / "docs" / "deep").mkdir(parents=True)
        (self.local / "docs" / "deep" / "a.txt").write_text("a")
        (self.local / "docs" / "b.txt").write_text("b")
        commit = self.commit("three")
        shutil.rmtree(self.local / "docs")
        (self.local / "docs").write_text("a file now")
        overlay = _remote.snapshot_dirty_overlay(self.local, *_remote.capture_uncommitted(self.local))
        self.stage(commit, deleted=overlay["deleted"], archive=overlay["archive"])
        self.assertEqual(tree(self.workspace()), tree(self.local))

    def test_an_unedited_workspace_reads_as_a_clean_pushed_commit_to_the_cleanup(self):
        from sandbox.resources.keepset.evidence import git_state
        self.stage(self.commits[0])
        self.assertEqual(git_state(self.workspace())[0], "clean")

    def test_simultaneous_starts_each_get_their_own_commit(self):
        jobs = [(self.commits[n % 2], self.workspace(f"-workspace-{n:014x}")) for n in range(6)]
        refs, errors = [self.push(commit) for commit, _path in jobs], []

        def run(job, ref):
            try:
                self.stage(job[0], workspace=job[1], ref=ref)
            except Exception as error:  # noqa: BLE001 - reported by the main thread
                errors.append(error)
        threads = [threading.Thread(target=run, args=item) for item in zip(jobs, refs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(errors, [])
        for commit, path in jobs:
            self.assertEqual((path / "who.txt").read_text(), ("one", "two")[self.commits.index(commit)])

    def test_a_project_with_a_branch_of_git_s_default_name_starts(self):
        self.push(self.commits[0])
        for branch in ("master", "main", "trunk"):
            git(self.repository, "update-ref", f"refs/heads/{branch}", self.commits[0])
        home = self.root / "gitconfig"
        for default in ("master", "main", "trunk"):
            home.mkdir(exist_ok=True)
            (home / ".gitconfig").write_text(f"[init]\n\tdefaultBranch = {default}\n")
            with self.subTest(default), patch.dict(os.environ, {"HOME": str(home)}):
                self.stage(self.commits[1])
                self.assertEqual(git(self.workspace(), "rev-parse", "HEAD", "master"), "\n".join(self.commits[::-1]))
                self.assertEqual((self.workspace() / ".git" / "HEAD").read_text().strip(), self.commits[1])

    def test_a_start_in_a_workspace_being_published_is_refused(self):
        with content.checkout_guard(self.workspace()), patch.object(content, "_held", threading.local()), \
                self.assertRaises(WorkspaceMaterializationError) as caught:
            self.stage(self.commits[0])
        self.assertEqual((caught.exception.code, caught.exception.detail["busy_cause"]),
                         ("workspace_materialization_busy", "checkout_guard_held"))

    def test_a_live_job_keeps_its_workspace_and_its_own_request_replays(self):
        self.stage(self.commits[0])
        self.rows = [{"job_id": "a" * 32, "request_id": "mine", "project_identity": "p",
                      "source_identity": "sha256:" + "1" * 64,
                      "submission_json": json.dumps({"source": {"content_digest": "sha256:" + "c" * 64}})}]
        with self.assertRaises(WorkspaceMaterializationError) as caught:
            self.stage(self.commits[1], request_id="other", project_identity="p")
        self.assertEqual(caught.exception.detail,
                         {"busy_cause": "active_job_owns_workspace", "holder_job_id": "a" * 32})
        self.assertEqual(self.stage(self.commits[0], request_id="mine", project_identity="p"),
                         "sha256:" + "c" * 64)
        self.assertEqual((self.workspace() / "who.txt").read_text(), "one")

    def test_a_cut_upload_is_refused_before_anything_is_built(self):
        with patch.object(staged_source, "_build") as build, self.assertRaises(WorkspaceMaterializationError):
            staged_source.stage(self.repository, self.workspace(), commit=self.commits[0], deleted=[],
                                archive=b"half", overlay_digest=dirty_overlay_fingerprint([], b"whole"),
                                ref=self.push(self.commits[0]), source_identity="sha256:" + "1" * 64)
        build.assert_not_called()

    def refused(self, code, commit=None, **options):
        with patch.object(staged_source, "_build") as build, self.assertRaises(WorkspaceMaterializationError) as caught:
            self.stage(commit or self.commits[1], **options)
        self.assertEqual((caught.exception.code, build.called), (code, False))

    def test_an_archive_with_anything_but_plain_files_inside_the_tree_is_refused_before_building(self):
        def member(name, kind=tarfile.REGTYPE, size=0, **fields):
            info = tarfile.TarInfo(name)
            info.type, info.size = kind, size
            for key, value in fields.items():
                setattr(info, key, value)
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w") as archive:
                archive.addfile(info, io.BytesIO(b"x" * size))
            return stream.getvalue()
        for archive in (member("../out"), member("a/../../out"), member("/out"), member(".git/config"),
                        member("sub/.GIT/hooks/x"), member("."), member("link", tarfile.SYMTYPE, linkname="/etc"),
                        member("hard", tarfile.LNKTYPE, linkname="who.txt"), member("pipe", tarfile.FIFOTYPE),
                        b"not a tar archive"):
            self.refused("source_content_invalid", archive=archive)
        for name in ("../out", "/out", ".git/HEAD", ""):
            self.refused("source_content_invalid", deleted=[name])
        with patch.object(staged_source, "MAX_OVERLAY_BYTES", 10):
            self.refused("source_content_invalid", archive=member("big", size=11))

    def test_nothing_is_written_or_deleted_below_a_symbolic_link_of_the_commit(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        (self.local / "linked").symlink_to(outside)
        commit = self.commit("three")
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            info = tarfile.TarInfo("linked/keep.txt")
            archive.addfile(info, io.BytesIO())
        for overlay in ({"archive": stream.getvalue()}, {"deleted": ["linked/keep.txt"]}):
            with self.assertRaises(WorkspaceMaterializationError):
                self.stage(commit, **overlay)
            self.assertEqual((outside / "keep.txt").read_text(), "keep")
        self.assertEqual((self.workspace().exists(), self.leftovers()), (False, []))
        # A link replaced by a directory of the same name is an ordinary edit.
        self.stage(commit, deleted=["linked"], archive=stream.getvalue())
        self.assertEqual((self.workspace() / "linked" / "keep.txt").read_bytes(), b"")

    def test_a_ref_that_is_gone_or_names_another_commit_is_refused_and_stays(self):
        ref = self.push(self.commits[1])
        self.refused("source_ref_changed", self.commits[0], ref=ref)
        self.assertEqual(git(self.repository, "rev-parse", ref), self.commits[1])
        self.refused("source_ref_changed", ref=staged_source.new_start_ref())
        self.refused("source_ref_changed", ref="refs/heads/main")
        self.stage(self.commits[1], ref=ref)
        self.refused("source_ref_changed", ref=ref)  # Published once.

    def test_an_object_moved_by_gc_during_the_copy_is_found_again(self):
        real, lost = os.link, []

        def link(source, target, **options):
            if not lost:
                lost.append(source)
                raise FileNotFoundError(source)
            return real(source, target, **options)
        with patch.object(os, "link", link):
            self.stage(self.commits[1])
        self.assertEqual(git(self.workspace(), "fsck", "--connectivity-only"), "")


class BoundTests(_Base):
    def refs(self):
        return git(self.repository, "for-each-ref", "--format=%(refname)", "refs/sandbox").split()

    def test_source_refs_of_finished_and_killed_starts_are_bounded(self):
        now = int(time.time())
        killed = f"refs/sandbox/start/{now - staged_source.START_REF_SECONDS - 60}-{'0' * 16}"
        running = f"refs/sandbox/start/{now - 60}-{'1' * 16}"
        self.push(self.commits[0], killed)
        self.push(self.commits[0], running)
        with patch.object(staged_source, "KEPT_BASES", 3):
            for number in range(5):
                self.stage(self.commit(f"c{number}"))
                self.stage(self.commits[1])
            names = self.refs()
        self.assertIn(running, names)
        self.assertNotIn(killed, names)
        bases = [name for name in names if name.startswith(staged_source.BASE_REFS)]
        self.assertEqual((len(bases), len(names)), (3, 4))
        self.assertEqual(len({name.rpartition("-")[2] for name in bases}), 3)

    def kill_at(self, count, commit, workspace):
        """SIGKILL a real process just before its rename number ``count``; True if it was killed."""
        ref = self.push(commit)
        child = os.fork()
        if child == 0:
            real, calls = os.rename, []

            def rename(*args, **options):
                calls.append(args)
                if len(calls) == count:
                    os.kill(os.getpid(), signal.SIGKILL)
                return real(*args, **options)
            status = 1
            try:
                os.rename = rename
                self.stage(commit, workspace=workspace, ref=ref)
                status = 0
            finally:
                os._exit(status)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        self.assertIn(code, (0, -signal.SIGKILL))
        return code != 0

    def accepts(self, workspace, digest):
        try:
            content.verify_content(workspace, digest)
            return True
        except ValueError:
            return False

    def test_no_job_is_accepted_after_a_kill_until_a_later_start_has_replaced_everything(self):
        workspace = self.workspace()
        old = self.stage(self.commits[0])
        inode = (workspace / "src").stat().st_ino
        (workspace / "src" / "built.js").write_text("output of the last job")
        count = 0
        while self.kill_at(count + 1, self.commits[1], workspace):
            count += 1
            with self.subTest(killed_before_rename=count):
                try:
                    mixed = content.content_digest(workspace)
                except subprocess.CalledProcessError:  # Half of .git has moved.
                    mixed = old
                self.assertFalse(self.accepts(workspace, mixed))
                self.assertEqual(len(list(self.repository.parent.rglob("built.js"))), 1)
                self.assertTrue(self.accepts(workspace, self.stage(self.commits[0])))
                self.assertEqual((tree(workspace), self.leftovers()),
                                 ({"who.txt": b"one", "src/one.txt": b"one"}, []))
                (workspace / "src" / "built.js").write_text("output of the last job")
        self.assertGreater(count, 8)
        self.assertEqual((workspace / "who.txt").read_text(), "two")
        self.assertEqual((workspace / "src").stat().st_ino, inode)

    def test_a_start_never_writes_in_another_workspace_or_drops_its_backup(self):
        other = self.workspace("-workspace-ffffffffffffff")
        self.stage(self.commits[0], workspace=other)
        self.kill_at(4, self.commits[1], other)
        backup = next(self.repository.parent.glob(f".{other.name}.backup-*"))
        before = tree(other), tree(backup)
        self.stage(self.commits[1])
        self.assertEqual((tree(other), tree(backup)), before)
        self.assertEqual(self.leftovers(), [backup.name])
        shutil.rmtree(other)  # What the cleanup of old workspaces does.
        self.stage(self.commits[0])
        self.assertEqual(self.leftovers(), [])

    def test_the_cleanup_keeps_a_repository_with_a_start_in_progress(self):
        from sandbox.resources.keepset.evidence import git_state
        self.assertEqual(git_state(self.repository)[0], "unverifiable")  # Nothing was ever checked out.
        git(self.local, "push", "-q", str(self.repository), f"{self.commits[0]}:refs/heads/deployed")
        git(self.repository, "checkout", "-q", "--detach", self.commits[0])
        self.assertEqual(git_state(self.repository)[0], "clean")
        ref = self.push(self.commits[1])
        self.assertEqual(git_state(self.repository), ("unverifiable", "job_start_in_progress"))
        self.stage(self.commits[1], ref=ref)
        self.assertEqual(git_state(self.repository)[0], "clean")

    def test_a_read_error_before_or_during_the_publication_loses_nothing(self):
        workspace = self.workspace()
        self.stage(self.commits[0])
        (workspace / "result.log").write_text("output of the last job")
        was, real = tree(workspace), os.listdir
        plan = plan_materialization(self.repository, workspace)
        parent = os.open(workspace.parent, os.O_RDONLY)
        self.addCleanup(os.close, parent)
        for failing in range(1, 7):
            staging = workspace.with_name(f".{workspace.name}.staging-{'0' * 16}")
            (staging / "src").mkdir(parents=True)
            (staging / "src" / "new.txt").write_text("new")
            calls = []

            def listdir(path):
                calls.append(path)
                if len(calls) == failing:
                    raise OSError(5, "Input/output error")
                return real(path)
            with self.subTest(failing=failing), patch.object(os, "listdir", listdir):
                try:
                    _publish(staging.name, plan, parent, rename=os.rename)
                except OSError:
                    pass
            if len(calls) < failing:
                break
            with self.subTest(failing=failing):
                kept = tree(workspace)
                if kept != {"src/new.txt": b"new"}:  # Else it failed after the last move.
                    self.assertEqual((kept, list(workspace.parent.glob(f".{workspace.name}.backup-*"))), (was, []))
                self.assertTrue(failing > 4 or kept == was)
            shutil.rmtree(staging, ignore_errors=True)

    def test_a_file_a_container_writes_during_a_failing_publication_is_not_overwritten(self):
        workspace = self.workspace()
        old = self.stage(self.commits[0])
        plan = plan_materialization(self.repository, workspace)
        parent = os.open(workspace.parent, os.O_RDONLY)
        self.addCleanup(os.close, parent)
        staging = workspace.with_name(f".{workspace.name}.staging-{'0' * 16}")
        staging.mkdir()
        (staging / "new.txt").write_text("new")

        def rename(source, target, **options):
            if source == "new.txt":
                raise OSError(5, "Input/output error")
            os.rename(source, target, **options)
            if source == "who.txt":
                (workspace / "who.txt").write_text("written by a container")
        with self.assertRaises(WorkspaceMaterializationError) as caught:
            _publish(staging.name, plan, parent, rename=rename)
        self.assertEqual(caught.exception.code, "workspace_publication_indeterminate")
        backup = next(workspace.parent.glob(f".{workspace.name}.backup-*"))
        self.assertEqual(((workspace / "who.txt").read_text(), (backup / "who.txt").read_text()),
                         ("written by a container", "one"))
        self.assertFalse(self.accepts(workspace, old))
        self.assertTrue(self.accepts(workspace, self.stage(self.commits[1])))

    def test_a_repository_removed_while_its_source_is_staged_is_named_as_such(self):
        for step in ("_git", "_build"):
            self.commit(step)
            commit, real = git(self.local, "rev-parse", "HEAD"), getattr(staged_source, step)
            ref = self.push(commit)

            def removed_first(*args, **options):
                shutil.rmtree(self.repository, ignore_errors=True)
                return real(*args, **options)
            with self.subTest(step), patch.object(staged_source, step, removed_first), \
                    self.assertRaises(WorkspaceMaterializationError) as caught:
                self.stage(commit, ref=ref)
            self.assertEqual(caught.exception.code, "workspace_source_unavailable")
            self.assertFalse(self.workspace().exists())
            self.repository.mkdir()
            git(self.repository, "init", "-q", "-b", "main")

    def test_a_repository_removed_during_the_planning_is_a_refusal_with_its_code(self):
        printed, stdin = io.StringIO(), SimpleNamespace(buffer=io.BytesIO(b"[]\n"))
        with patch("sandbox.resources.host_guard.host_runtime", return_value=self.root / "home" / "runtime"), \
                patch("sandbox.workspaces.checkout.plan_materialization", side_effect=FileNotFoundError), \
                patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", printed):
            status = staged_source._main([
                "--project", "app", "--label", "remote", "--commit", self.commits[0], "--ref", "refs/x",
                "--overlay-digest", str(dirty_overlay_fingerprint([], b"")), "--source-identity", "x"])
        self.assertEqual((status, json.loads(printed.getvalue())["code"]), (1, "workspace_source_unavailable"))


class CaptureTests(_Base):
    def deploy(self, during_push=lambda: None):
        pushed = []

        def push(remote, root, target, branch, **options):
            pushed.append((options["pinned_commit"], options["destination"], branch))
            during_push()
        with patch.object(_remote, "remote_network_capacity_admission", return_value={"ok": True}) as network, \
                patch.object(_remote, "ensure_deploy_repo", return_value="/srv/app"), \
                patch.object(_remote, "push_commits", push), \
                patch.object(_remote, "update_target_to", side_effect=AssertionError("shared checkout")):
            deployed = _remote.deploy_exact_working_tree({"_remote_name": "box"}, self.local, start_ref="refs/x")
        network.assert_called_once()
        self.assertEqual(pushed, [(deployed["commit"], "refs/x", None)])
        return deployed

    def test_edits_and_commits_made_during_the_push_do_not_join_the_start(self):
        (self.local / "who.txt").write_text("edited")

        def meanwhile():
            (self.local / "who.txt").write_text("too late")
            self.commit("three")
        deployed = self.deploy(meanwhile)
        self.assertEqual(deployed["commit"], self.commits[1])
        self.assertIn(b"edited", deployed["overlay"]["archive"])
        self.assertNotIn(b"too late", deployed["overlay"]["archive"])

    def test_a_commit_that_moves_while_the_files_are_read_is_captured_again(self):
        real, moved = _remote.snapshot_dirty_overlay, []

        def snapshot(*args, **options):
            value = real(*args, **options)
            if not moved:
                moved.append(self.commit("three"))
            return value
        (self.local / "who.txt").write_text("edited")
        with patch.object(_remote, "snapshot_dirty_overlay", snapshot):
            deployed = self.deploy()
        self.assertEqual((deployed["commit"], deployed["overlay"]["archive"]), (moved[0], b""))


class SubmitTests(_Base):
    """The real transport; the remote is this machine, reached through a shell."""
    BASIC = ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]

    def setUp(self):
        super().setUp()
        (self.local / "who.txt").write_text("edited")
        self.capabilities = [*self.BASIC, staged_source.CONTRACT]
        self.commands, self.pushes, self.answer = [], 0, lambda words, run: run()
        from tests.subprocess_support import synthetic_environment
        self.environment = synthetic_environment({"SANDBOX_HOME": str(self.root / "home"),
                                                  "PYTHONDONTWRITEBYTECODE": "1"})

    def ssh(self, _remote_record, command, timeout=30, input_data=None):
        words = shlex.split(command)
        self.commands.append(words)
        if "job-start" in words:
            def accept():
                return SimpleNamespace(returncode=1, stdout='{"ok":false,"error":"stop here"}', stderr="")
            return self.answer(words, accept)
        if "job-list" in words:  # The read-only lookup after a lost answer.
            return SimpleNamespace(returncode=255, stdout="", stderr="")

        def run():
            return subprocess.run([sys.executable if word == "python3" else word for word in words],
                                  input=input_data, capture_output=True, timeout=60, env=self.environment)
        return self.answer(words, run)

    def deploy(self, remote, root, *, start_ref=None, **_options):
        self.pushes += 1
        overlay = _remote.snapshot_dirty_overlay(root, *_remote.capture_uncommitted(root))
        value = {"target_path": str(self.repository), "commit": self.commits[1], "dirty": True,
                 "dirty_digest": overlay["digest"], "identity": "sha256:" + "1" * 64}
        if start_ref:
            self.push(self.commits[1], start_ref)
            return {**value, "start_ref": start_ref, "overlay": overlay}
        return {**value, "content_digest": "sha256:" + "b" * 64}

    def submit(self):
        remote = {"provisioned": True, "capabilities": self.capabilities}
        transport = RemoteJobTransport(deploy=self.deploy, ssh_run=self.ssh, remote_lookup=lambda _name: remote,
                                       remote_sb_path=lambda _remote: str(ROOT / "sb"))
        transport._busy_initial_delay, transport._busy_min_retry_seconds = .01, .01
        transport.workspace_busy_wait_seconds = 2
        transport.submit(JobSubmission(
            "exec", str(self.local), "app", "remote", "default", ("true",), 60,
            SourceIdentity("sha256:" + "0" * 64), remote_name="box", request_id="req-1"))

    def kinds(self):
        return [next((verb for verb in ("job-start", "job-list") if verb in words), None)
                or words[words.index("-m") + 1].rpartition(".")[2] for words in self.commands]

    def staged(self):
        return next(path for path in self.repository.parent.iterdir() if path.name.startswith("app-workspace-"))

    def test_the_job_starts_on_the_measured_bytes_of_its_own_workspace(self):
        with self.assertRaisesRegex(RemoteJobTransportError, "acceptance failed"):
            self.submit()
        self.assertEqual((self.kinds(), self.pushes), (["staged_source", "job-start"], 1))
        words = self.commands[-1]
        self.assertEqual((self.staged() / "who.txt").read_text(), "edited")
        self.assertEqual(words[words.index("--source-content-digest") + 1],
                         content.content_digest(self.staged(), expected_commit=self.commits[1]))

    def test_a_remote_without_the_contract_keeps_the_shared_checkout(self):
        self.capabilities = self.BASIC
        self.answer = lambda words, run: run() if "job-start" in words else SimpleNamespace(
            returncode=0, stdout='{"ok":true}', stderr="")
        with self.assertRaisesRegex(RemoteJobTransportError, "acceptance failed"):
            self.submit()
        self.assertEqual(self.kinds(), ["checkout", "job-start"])
        self.assertIsNone(own_start_ref({"capabilities": self.BASIC}))

    def test_a_lost_staging_answer_is_not_a_refusal_and_nothing_is_sent_again(self):
        def timeout(_words, run):
            run()
            raise subprocess.TimeoutExpired("ssh", 1)

        def dropped(_words, run):
            run()
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"ValueError: source_content_changed")

        def busy(_words, run):
            return SimpleNamespace(returncode=255, stderr=b"", stdout=json.dumps({
                "ok": False, "code": "workspace_materialization_busy", "error": "busy",
                "detail": {"busy_cause": "checkout_guard_held"}}).encode())

        def cut(_words, run):
            return SimpleNamespace(returncode=0, stdout=run().stdout[:20], stderr=b"")
        for answer in (timeout, dropped, busy, cut):
            with self.subTest(answer=answer.__name__):
                self.commands, self.pushes, self.answer = [], 0, answer
                with self.assertRaises(RemoteJobTransportError) as caught:
                    self.submit()
                self.assertNotIsInstance(caught.exception, RemoteJobWorkspaceBusy)
                self.assertEqual((self.kinds(), self.pushes), (["staged_source"], 1))

    def test_a_repository_removed_after_the_push_refuses_the_start_and_the_next_one_works(self):
        def removed(_words, run):
            shutil.rmtree(self.repository)
            return run()
        self.answer = removed
        with self.assertRaisesRegex(RemoteJobTransportError, "workspace_source_unavailable"):
            self.submit()
        self.assertEqual((self.kinds(), self.leftovers()), (["staged_source"], []))
        self.repository.mkdir()  # What ensure_deploy_repo does before every push.
        git(self.repository, "init", "-q")
        self.answer = lambda _words, run: run()
        with self.assertRaisesRegex(RemoteJobTransportError, "acceptance failed"):
            self.submit()
        self.assertEqual((self.staged() / "who.txt").read_text(), "edited")

    def test_a_second_ask_that_gets_no_answer_is_not_reported_as_busy(self):
        def answer(_words, run):
            if len(self.commands) == 1:
                return SimpleNamespace(returncode=1, stderr=b"", stdout=json.dumps({
                    "ok": False, "code": "workspace_materialization_busy", "error": "busy",
                    "detail": {"busy_cause": "checkout_guard_held"}}).encode())
            raise subprocess.TimeoutExpired("ssh", 1)
        self.answer = answer
        with self.assertRaises(RemoteJobTransportError) as caught:
            self.submit()
        self.assertEqual((caught.exception.code, self.kinds()), ("remote_ssh_timeout", ["staged_source"] * 2))

    def test_a_lost_acceptance_answer_starts_no_second_job(self):
        def lost(words, run):
            if "job-start" in words:
                return SimpleNamespace(returncode=255, stdout="", stderr="ValueError: source_content_changed")
            return run()
        self.answer = lost
        with self.assertRaises(RemoteJobTransportError) as caught:
            self.submit()
        self.assertEqual(caught.exception.detail["acceptance"], "unknown")
        self.assertEqual(self.kinds()[:2], ["staged_source", "job-start"])
        self.assertEqual((set(self.kinds()[2:]), self.pushes), ({"job-list"}, 1))

    def test_a_workspace_busy_for_a_moment_is_asked_again_without_a_second_push(self):
        busy = [{"busy_cause": "checkout_guard_held"}]

        def answer(_words, run):
            if busy:
                return SimpleNamespace(returncode=1, stderr=b"", stdout=json.dumps({
                    "ok": False, "code": "workspace_materialization_busy", "error": "busy",
                    "detail": busy.pop()}).encode())
            return run()
        self.answer = answer
        with self.assertRaisesRegex(RemoteJobTransportError, "acceptance failed"):
            self.submit()
        self.assertEqual((self.kinds(), self.pushes), (["staged_source"] * 2 + ["job-start"], 1))
        self.commands = []
        busy.append({"busy_cause": "active_job_owns_workspace", "holder_job_id": "a" * 32})
        with self.assertRaises(RemoteJobWorkspaceBusy):
            self.submit()
        self.assertEqual(self.kinds(), ["staged_source"])


if __name__ == "__main__":
    unittest.main()
