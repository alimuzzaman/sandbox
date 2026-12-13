"""The side-by-side release program runs for real against a private home."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.jobs import scope
from sandbox.remote_runtime import releases
from sandbox.services import runtime_revision as revision
from tests.subprocess_support import run_test_process, synthetic_environment

OLD, NEW, OTHER = "a" * 24, "b" * 24, "c" * 24


def _run(home: Path, *args: str, env=None):
    return run_test_process([sys.executable, "-c", releases.PROGRAM, str(home), *args],
                            capture_output=True, text=True, timeout=60,
                            env=env or {"PATH": "/usr/bin:/bin"})


def _complete(home: Path, name: str, text: str = "new") -> Path:
    root = home / "releases"
    root.mkdir(mode=0o700, exist_ok=True)
    release = root / name
    release.mkdir(mode=0o700)
    (release / "id").write_text(text)
    fd = os.open(release / ".release.json", os.O_CREAT | os.O_WRONLY, 0o600)
    os.write(fd, json.dumps({"name": name, "state": "complete",
                             "runtime_revision": name}).encode())
    os.close(fd)
    return release


class ReleaseLayoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "sandbox"
        (self.home / "runtime").mkdir(parents=True)
        self.home.chmod(0o700)
        self.unit = self.base / "unit"
        self.unit.write_text(f"Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION={OLD}\n")
        self.origin = self.home / "runtime" / "owner-origin.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _legacy(self):
        (self.home / "sb-src").mkdir()
        (self.home / "sb-src" / "id").write_text("old")

    def _activate(self, name):
        result = _run(self.home, "activate", name, str(self.unit), str(self.origin))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_conversion_keeps_sb_src_usable_and_reverts_to_the_plain_directory(self):
        self._legacy()
        (self.home / "runtime" / "source-revision.json").write_text('{"x":1}')
        _complete(self.home, NEW)
        state = self._activate(NEW)
        self.assertEqual(os.readlink(self.home / "sb-src"), "current")
        self.assertEqual(os.readlink(self.home / "current"), f"releases/{NEW}")
        self.assertEqual(os.readlink(self.home / "previous"), f"releases/{OLD}")
        self.assertEqual((self.home / "sb-src" / "id").read_text(), "new")
        self.assertEqual((self.home / "releases" / OLD / "id").read_text(), "old")
        self.assertEqual((self.home / "releases" / OLD / ".service-unit").read_text(),
                         self.unit.read_text())
        rollback = _run(self.home, "rollback-target")
        self.assertEqual(rollback.stdout.strip(), OLD)
        reverted = _run(self.home, "revert", state)
        self.assertEqual(reverted.returncode, 0, reverted.stderr)
        self.assertFalse((self.home / "sb-src").is_symlink())
        self.assertEqual((self.home / "sb-src" / "id").read_text(), "old")
        self.assertEqual(sorted(p.name for p in (self.home / "sb-src").iterdir()), ["id"])
        self.assertFalse(os.path.lexists(self.home / "current"))
        self.assertFalse(os.path.lexists(self.home / "previous"))
        self.assertFalse((self.home / "releases" / OLD).exists())

    def test_flip_moves_current_and_previous_and_revert_restores_both(self):
        self._legacy()
        _complete(self.home, NEW)
        self._activate(NEW)
        _complete(self.home, OTHER, "other")
        state = self._activate(OTHER)
        self.assertEqual((self.home / "sb-src" / "id").read_text(), "other")
        self.assertEqual(os.readlink(self.home / "previous"), f"releases/{NEW}")
        self.assertEqual(_run(self.home, "revert", state).returncode, 0)
        self.assertEqual(os.readlink(self.home / "current"), f"releases/{NEW}")
        self.assertEqual(os.readlink(self.home / "previous"), f"releases/{OLD}")

    def test_incomplete_release_is_refused_before_any_change(self):
        self._legacy()
        (self.home / "releases").mkdir(mode=0o700)
        (self.home / "releases" / NEW).mkdir()
        result = _run(self.home, "activate", NEW, str(self.unit), str(self.origin))
        self.assertEqual(result.returncode, 3)
        self.assertFalse((self.home / "sb-src").is_symlink())
        self.assertFalse(os.path.lexists(self.home / "current"))

    def test_restore_puts_back_the_recorded_unit_and_receipts(self):
        self._legacy()
        _complete(self.home, NEW)
        self._activate(NEW)
        receipt = self.home / "runtime" / "source-revision.json"
        self.unit.write_text("unit-new\n")
        receipt.write_text("receipt-new")
        recorded = _run(self.home, "record", NEW, str(self.unit), str(receipt), str(self.origin))
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.unit.write_text("changed\n")
        receipt.unlink()
        restored = _run(self.home, "restore", NEW, str(self.unit), str(receipt), str(self.origin))
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(self.unit.read_text(), "unit-new\n")
        self.assertEqual(receipt.read_text(), "receipt-new")
        self.assertFalse(self.origin.exists())

    def test_gc_keeps_current_previous_and_the_last_three(self):
        self._legacy()
        names = [format(i, "x") * 24 for i in range(1, 7)]
        for index, name in enumerate(names):
            _complete(self.home, name)
            self._activate(name)
            os.utime(self.home / "releases" / name / ".release.json", (1000 + index, 1000 + index))
        os.utime(self.home / "releases" / OLD / ".release.json", (1, 1))
        result = _run(self.home, "gc")
        self.assertEqual(result.returncode, 0, result.stderr)
        left = sorted(p.name for p in (self.home / "releases").iterdir() if not p.name.startswith("."))
        self.assertEqual(left, sorted(names[-3:]))
        self.assertEqual(os.readlink(self.home / "current"), f"releases/{names[-1]}")

    def test_gc_keeps_a_release_an_unfinished_job_was_admitted_with(self):
        import sqlite3
        self._legacy()
        names = [format(i, "x") * 24 for i in range(1, 7)]
        for index, name in enumerate(names):
            _complete(self.home, name)
            self._activate(name)
            os.utime(self.home / "releases" / name / ".release.json", (1000 + index, 1000 + index))
        os.utime(self.home / "releases" / OLD / ".release.json", (1, 1))
        jobs = self.home / "runtime" / "jobs"
        jobs.mkdir(parents=True)
        db = sqlite3.connect(jobs / "registry.sqlite3")
        db.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, lifecycle TEXT)")
        releases_root = os.path.realpath(self.home / "releases")
        for job, name, lifecycle in (("a" * 32, names[0], "queued"), ("b" * 32, names[1], "succeeded")):
            db.execute("INSERT INTO jobs VALUES (?, ?)", (job, lifecycle))
            (jobs / job).mkdir()
            (jobs / job / "release.json").write_text(json.dumps(f"{releases_root}/{name}"))
        db.commit(); db.close()
        (self.home / "releases" / (".gc-" + "9" * 24)).mkdir()
        result = _run(self.home, "gc")
        self.assertEqual(result.returncode, 0, result.stderr)
        left = sorted(p.name for p in (self.home / "releases").iterdir() if not p.name.startswith("."))
        # The queued job's release stays; the finished job's does not.
        self.assertEqual(left, sorted([names[0], *names[-3:]]))
        self.assertEqual([p.name for p in (self.home / "releases").iterdir() if p.name.startswith(".gc-")], [])
        # An unreadable registry keeps every named release.
        (jobs / "registry.sqlite3").write_bytes(b"not a database")
        (jobs / ("b" * 32) / "release.json").write_text(json.dumps(f"{releases_root}/{names[-3]}"))
        _complete(self.home, "8" * 24)
        self._activate("8" * 24)
        result = _run(self.home, "gc")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / "releases" / names[0]).exists())
        self.assertTrue((self.home / "releases" / names[-3]).exists())

    def test_gc_terminal_lifecycles_match_the_job_model(self):
        import ast
        from sandbox.jobs.models import TERMINAL_LIFECYCLES
        assigned = [ast.literal_eval(node.value) for node in ast.parse(releases.PROGRAM).body
                    if isinstance(node, ast.Assign)
                    and [getattr(t, "id", None) for t in node.targets] == ["TERMINAL"]]
        self.assertEqual([set(value) for value in assigned], [{item.value for item in TERMINAL_LIFECYCLES}])

    def test_gc_removes_only_old_unused_upload_stages(self):
        self._legacy()
        old = self.home / (".sb-src-stage-" + "a" * 12 + "-" + "b" * 32)
        tmp = self.home / ".sb-src-stage-tmp.Ab12Cd"
        fresh = self.home / (".sb-src-stage-" + "c" * 12 + "-" + "d" * 32)
        used = self.home / ".sb-src-stage-tmp.Zz99Yy"
        other = self.home / ".sb-src-stage-keepme"
        for path in (old, tmp, fresh, used, other):
            (path / "tree").mkdir(parents=True)
        for path in (old, tmp, used, other):
            os.utime(path, (1000, 1000))
        holder = subprocess.Popen(["sleep", "60"], cwd=used, env=synthetic_environment(),
                                  stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: (holder.kill(), holder.wait(10)))
        result = _run(self.home, "gc")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [old.name, tmp.name] + ([] if sys.platform.startswith("linux") else [used.name])
        self.assertEqual(json.loads(result.stdout)["stages_removed"], sorted(expected))
        self.assertFalse(old.exists() or tmp.exists())
        self.assertTrue(fresh.exists() and other.exists())
        if sys.platform.startswith("linux"):
            self.assertTrue(used.exists())

    def _stage(self, receipt, source, changes=()):
        """A staged release as an upload leaves it; returns its ``prepare`` arguments."""
        name = ".sb-src-stage-" + source[:12] + "-" + "e" * 32
        tree = self.home / name / "tree"
        files = {
            "sandbox/hermes/cron-catalog.json": "{}",
            "sandbox/services/runtime_revision.py": Path(revision.__file__).read_text(),
            "sb": "#!/bin/sh\necho \"$PWD\" >> \"$BUILD_LOG\"\n",
            "tools/helper.py": "one\n",
            "skills/fix/SKILL.md": "one\n",
            "docs/guide.md": "one\n",
            # The helper must be handed the release it is building as its source.
            "scripts/provision_image_stage_helper.py":
                "import os,sys\nargs=sys.argv\nroot=args[args.index('--source-root')+1]\n"
                "assert os.path.basename(os.path.dirname(root)) == 'releases', root\n",
            **dict(changes)}
        for relative, text in files.items():
            (tree / relative).parent.mkdir(parents=True, exist_ok=True)
            (tree / relative).write_text(text)
        (tree / "sb").chmod(0o700)
        (self.home / name).chmod(0o700)
        tree.chmod(0o700)
        fd = os.open(self.home / name / "receipt.json", os.O_CREAT | os.O_WRONLY, 0o600)
        os.write(fd, receipt.encode())
        os.close(fd)
        return ("prepare", name, receipt, revision.runtime_revision(tree), source)

    def _build_environment(self):
        fake = self.base / "bin"
        fake.mkdir()
        # python3 -m venv makes a venv whose python records its calls.
        (fake / "python3").write_text(
            "#!/bin/sh\nif [ \"$1\" = -m ] && [ \"$2\" = venv ]; then mkdir -p \"$3/bin\"; "
            "printf '#!/bin/sh\\necho venv \"$@\" >> \"$BUILD_LOG\"\\n' > \"$3/bin/python\"; "
            "chmod 700 \"$3/bin/python\"; exit 0; fi\n"
            f"exec {sys.executable} \"$@\"\n")
        (fake / "python3").chmod(0o700)
        return {"PATH": f"{fake}:/usr/bin:/bin", "BUILD_LOG": str(self.base / "build.log"),
                "HOME": str(self.base)}

    def _prepare(self, args, env):
        result = _run(self.home, *args, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_prepare_builds_in_place_and_reuses_a_complete_release(self):
        env = self._build_environment()
        args = self._stage('{"r":1}', "f" * 40)
        self.assertEqual(self._prepare(args, env), {"release": args[3], "state": "built"})
        release = self.home / "releases" / args[3]
        self.assertTrue((release / ".release.json").is_file())
        self.assertIn(str(release), (self.base / "build.log").read_text())
        self.assertFalse((self.home / args[1]).exists())
        self.assertEqual(self._prepare(self._stage('{"r":1}', "f" * 40), env),
                         {"release": args[3], "state": "reused"})

    def test_a_change_only_under_tools_is_installed(self):
        env = self._build_environment()
        first = self._prepare(self._stage("{}", "f" * 40), env)
        second = self._prepare(self._stage("{}", "d" * 40, {"tools/helper.py": "two\n"}), env)
        self.assertEqual(second["state"], "built")
        self.assertNotEqual(first["release"], second["release"])
        self._activate(second["release"])
        self.assertEqual((self.home / "sb-src/tools/helper.py").read_text(), "two\n")

    def test_a_kept_release_reports_the_source_it_was_built_from(self):
        env = self._build_environment()
        receipt = self.home / "runtime" / "source-revision.json"
        release = self._prepare(self._stage("{}", "f" * 40), env)["release"]
        kept = self._prepare(self._stage("{}", "d" * 40, {"docs/guide.md": "two\n"}), env)
        self.assertEqual(kept, {"release": release, "state": "reused"})
        expected = {"schema_version": 1, "source_revision": "f" * 40}
        self.assertEqual(_run(self.home, "source", release, str(receipt)).returncode, 0)
        self.assertEqual(json.loads(receipt.read_text()), expected)
        # An install from before this rule recorded a source it never installed.
        receipt.write_text(json.dumps({"schema_version": 1, "source_revision": "d" * 40}))
        for action in ("record", "restore"):
            done = _run(self.home, action, release, str(self.unit), str(receipt), str(self.origin))
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(receipt.read_text()), expected)

    def test_prepare_puts_back_files_changed_in_a_kept_release(self):
        env = self._build_environment()
        name = self._prepare(self._stage("{}", "f" * 40), env)["release"]
        release = self.home / "releases" / name
        (release / "tools/helper.py").write_text("edited\n")
        (release / "sandbox/hermes/cron-catalog.json").unlink()
        (release / ".release-files.json").write_text("{")
        (release / "tools/local.txt").write_text("kept\n")
        (release / "skills/fix/SKILL.md").write_text("edited here\n")
        (release / "sb").chmod(0o600)
        self.assertNotEqual(revision.runtime_revision(release), name)
        self.assertEqual(self._prepare(self._stage("{}", "f" * 40), env)["state"], "reused")
        self.assertEqual(revision.runtime_revision(release), name)
        self.assertEqual((release / "tools/helper.py").read_text(), "one\n")
        self.assertEqual((release / "tools/local.txt").read_text(), "kept\n")
        self.assertEqual((release / "skills/fix/SKILL.md").read_text(), "edited here\n")
        self.assertTrue(os.access(release / "sb", os.X_OK))
        self.assertEqual(list(release.rglob("*.release-repair*")), [])
        # A full disk halfway changes nothing.
        for name in ("sb", "tools/helper.py"):
            (release / name).write_text("edited\n")
        copy, calls = revision.shutil.copy2, []

        def second_fails(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return copy(*args, **kwargs)
        tree = self.home / self._stage("{}", "f" * 40)[1] / "tree"
        revision.seal(tree)
        with patch.object(revision.shutil, "copy2", second_fails), self.assertRaises(OSError):
            revision.repair(release, tree)
        for name in ("sb", "tools/helper.py"):
            self.assertEqual((release / name).read_text(), "edited\n")
        self.assertEqual(list(release.rglob("*.release-repair*")), [])

    def test_prepare_never_writes_through_a_linked_folder(self):
        env = self._build_environment()
        name = self._prepare(self._stage("{}", "f" * 40), env)["release"]
        tools = self.home / "releases" / name / "tools"
        outside = self.base / "working-copy"
        tools.rename(outside)
        (outside / "helper.py").write_text("my work\n")
        tools.symlink_to(outside)
        refused = _run(self.home, *self._stage("{}", "f" * 40), env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("tools in the installed release is a link", refused.stderr)
        self.assertEqual((outside / "helper.py").read_text(), "my work\n")

    def test_a_build_that_changes_shipped_files_is_not_completed(self):
        args = self._stage("{}", "f" * 40, {"sb": "#!/bin/sh\necho changed > tools/helper.py\n"})
        built = _run(self.home, *args, env=self._build_environment())
        self.assertNotEqual(built.returncode, 0)
        self.assertIn("building the release changed its files", built.stderr)
        self.assertFalse((self.home / "releases" / args[3] / ".release.json").exists())

    def test_prepare_refuses_files_that_are_not_the_named_revision(self):
        env = self._build_environment()
        args = self._stage("{}", "f" * 40)
        wrong = _run(self.home, *args[:3], NEW, args[4], env=env)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn(f"staged files are revision {args[3]}, not {NEW}", wrong.stderr)
        unnamed = self._stage("{}", "d" * 40, {"surprise/new.py": ""})
        refused = _run(self.home, *unnamed, env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("surprise", refused.stderr)
        self.assertFalse((self.home / "releases").exists())

    def test_a_release_named_by_the_previous_digest_stays_the_rollback(self):
        self._legacy()
        _complete(self.home, OTHER, "previous digest")
        self._activate(OTHER)
        release = self._prepare(self._stage("{}", "f" * 40), self._build_environment())["release"]
        self._activate(release)
        self.assertEqual(_run(self.home, "rollback-target").stdout.strip(), OTHER)
        self.assertEqual(_run(self.home, "gc").returncode, 0)
        self.assertEqual((self.home / "releases" / OTHER / "id").read_text(), "previous digest")

    def test_real_image_helper_provisions_from_the_release_without_sb_src(self):
        root = Path(__file__).resolve().parents[1]
        release = _complete(self.home, NEW)
        (release / "sandbox" / "hosting" / "images").mkdir(parents=True)
        (release / "sandbox" / "hosting" / "images" / "staging_helper.py").write_bytes(
            (root / "sandbox" / "hosting" / "images" / "staging_helper.py").read_bytes())
        self.assertFalse(os.path.lexists(self.home / "sb-src"))
        result = run_test_process(
            [sys.executable, str(root / "scripts" / "provision_image_stage_helper.py"),
             "--sandbox-home", str(self.home), "--runtime-revision", "f" * 40,
             "--source-root", str(release)],
            capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(result.returncode, 0, result.stderr)
        bundles = list((self.home / "runtime" / "helpers" / "image-stage").iterdir())
        self.assertEqual(len(bundles), 1)
        self.assertTrue(bundles[0].name.endswith("-revision-" + "f" * 40))

    def test_prepare_refuses_a_mismatched_receipt(self):
        stage_name = ".sb-src-stage-" + "f" * 12 + "-" + "e" * 32
        tree = self.home / stage_name / "tree"
        (tree / "scripts").mkdir(parents=True)
        (tree / "sb").write_text("")
        (tree / "scripts" / "provision_image_stage_helper.py").write_text("")
        (self.home / stage_name).chmod(0o700)
        tree.chmod(0o700)
        fd = os.open(self.home / stage_name / "receipt.json", os.O_CREAT | os.O_WRONLY, 0o600)
        os.write(fd, b"other")
        os.close(fd)
        result = _run(self.home, "prepare", stage_name, "expected", NEW, "f" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / "releases" / NEW).exists())


class SupervisorScopeTest(unittest.TestCase):
    def setUp(self):
        scope._probe_ok = False

    def test_service_cgroup_detection(self):
        self.assertTrue(scope.in_service_cgroup(
            "/user.slice/user-1.slice/user@1.service/app.slice/sandbox-mcp-remote.service"))
        self.assertFalse(scope.in_service_cgroup(
            "/user.slice/user-1.slice/user@1.service/app.slice/sandbox-job-x.scope"))
        self.assertFalse(scope.in_service_cgroup("/user.slice/user-1.slice/user@1.service"))
        self.assertFalse(scope.in_service_cgroup("/user.slice/user-1.slice/session-4.scope"))

    def test_linux_launch_gets_its_own_scope(self):
        with patch.object(scope.sys, "platform", "linux"), \
                patch.object(scope.shutil, "which", return_value="/usr/bin/systemd-run"), \
                patch.object(scope, "_probe", return_value=True), \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1"}):
            argv, env = scope.scoped_launch(["py", "-m", "sandbox.jobs.supervisor", "d"],
                                            job_id="d" * 32)
        self.assertEqual(argv[:5], ["systemd-run", "--user", "--scope", "--quiet", "--collect"])
        self.assertTrue(argv[5].startswith("--unit=sandbox-job-" + "d" * 16 + "-"))
        self.assertEqual(argv[-4:], ["py", "-m", "sandbox.jobs.supervisor", "d"])
        self.assertIsNone(env)

    def test_added_manager_variables_are_stripped_from_the_supervisor(self):
        with patch.object(scope.sys, "platform", "linux"), \
                patch.object(scope.shutil, "which", return_value="/usr/bin/systemd-run"), \
                patch.object(scope, "_probe", return_value=True), \
                patch.object(scope.os.path, "isdir", return_value=True), \
                patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            argv, env = scope.scoped_launch(["py"], job_id="d" * 32)
        self.assertEqual(argv[:3], ["env", "XDG_RUNTIME_DIR=/run/user/%d" % os.getuid(), "systemd-run"])
        index = argv.index("--")
        self.assertEqual(argv[index + 1:], ["env", "-u", "XDG_RUNTIME_DIR", "py"])
        self.assertIsNone(env)

    def test_no_scope_inside_a_service_refuses_and_elsewhere_runs_plain(self):
        with patch.object(scope.sys, "platform", "linux"), \
                patch.object(scope.shutil, "which", return_value=None):
            with patch.object(scope, "in_service_cgroup", return_value=True), \
                    self.assertRaises(scope.ScopeUnavailable):
                scope.scoped_launch(["py"], job_id="d" * 32)
            with patch.object(scope, "in_service_cgroup", return_value=False):
                self.assertEqual(scope.scoped_launch(["py"], job_id="d" * 32), (["py"], None))

    def test_off_linux_is_unchanged(self):
        with patch.object(scope.sys, "platform", "darwin"):
            self.assertEqual(scope.scoped_launch(["py"], job_id="x"), (["py"], None))


if __name__ == "__main__":
    unittest.main()

