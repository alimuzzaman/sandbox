"""The runtime revision covers everything a release ships and can run."""
from __future__ import annotations

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sandbox.core._remote as sr
from sandbox.remote_runtime import verdict
from sandbox.remote_runtime.protocol import local_protocol
from sandbox.services import runtime_revision as revision

ROOT = Path(__file__).resolve().parents[1]


def previous_revision(root: Path) -> str:
    """The digest controllers used before ``tools/`` and the rest were covered."""
    parts = [root / "VERSION", root / "sb", root / "scripts" / "provision_ci_cleanup_broker.py",
             *(root / "sandbox").rglob("*.py"), *(root / "mcp" / "wp-server").rglob("*.py")]
    digest = hashlib.sha256()
    for path in sorted((p for p in parts if p.is_file() and ".venv" not in p.parts
                        and "__pycache__" not in p.parts),
                       key=lambda p: p.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big") + relative + path.read_bytes())
    return digest.hexdigest()[:24]


class ShippedFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for name in ("VERSION", "sb", "sandbox/code.py", "sandbox/data.json", "tools/helper.py",
                     "tools/install.sh", "config/web.js", "skills/fix/SKILL.md", "docs/guide.md",
                     "tests/test_code.py"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("one\n")

    def changed(self, name: str) -> bool:
        path = self.root / name
        before = revision.runtime_revision(self.root)
        kept = path.read_text() if path.exists() else None
        path.write_text("two\n")
        after = revision.runtime_revision(self.root)
        path.unlink() if kept is None else path.write_text(kept)
        return before != after

    def test_a_change_to_any_file_the_runtime_uses_is_a_new_revision(self):
        for name in ("tools/helper.py", "tools/install.sh", "tools/new.sh", "config/web.js",
                     "skills/fix/SKILL.md", "sandbox/data.json", "sandbox/code.py", "VERSION"):
            with self.subTest(name=name):
                self.assertTrue(self.changed(name))

    def test_docs_tests_and_generated_files_keep_the_revision(self):
        for name in ("docs/guide.md", "tests/test_code.py", "tools/._helper.py", "tools/x.pyc",
                     ".env", ".release.json"):
            with self.subTest(name=name):
                self.assertFalse(self.changed(name))

    def test_losing_the_executable_bit_is_a_new_revision(self):
        path = self.root / "tools/install.sh"
        path.chmod(0o755)
        before = revision.runtime_revision(self.root)
        path.chmod(0o644)
        self.assertNotEqual(before, revision.runtime_revision(self.root))

    def git(self, *args, root=None):
        return subprocess.run(
            ["git", "-C", str(root or self.root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30, check=False)

    def test_every_path_in_the_repository_is_hashed_or_left_out_by_name(self):
        listed = self.git("ls-files", "-z", root=ROOT)
        if listed.returncode:
            self.skipTest("not a git checkout")
        shipped = {name for name in listed.stdout.split("\0") if name}
        hashed = {path.relative_to(ROOT).as_posix()
                  for path in revision.runtime_revision_sources(ROOT)}
        self.assertEqual({name for name in shipped - hashed
                          if name.split("/")[0] not in revision.NOT_HASHED}, set())
        self.assertFalse(set(revision.HASHED) & set(revision.NOT_HASHED))
        # A staged release has no git: the same files must come from the walk.
        self.assertLessEqual({name for name in shipped if name.split("/")[0] in revision.HASHED},
                             set(revision._walk(ROOT)))

    def test_a_checkout_and_its_export_agree_whatever_git_ignores(self):
        exported = revision.runtime_revision(self.root)
        (self.root / ".gitignore").write_text("package-lock.json\n.env*\n")
        if self.git("init", "-q").returncode:
            self.skipTest("git is unavailable")
        self.git("add", "-A")
        (self.root / "tools/package-lock.json").write_text("{}")
        (self.root / "sandbox/.env.local").write_text("x")
        self.assertEqual(revision.runtime_revision(self.root), exported)
        (self.root / "tools/new.py").write_text("not ignored\n")
        self.assertNotEqual(revision.runtime_revision(self.root), exported)
        (self.root / "tools/new.py").unlink()
        (self.root / "tools/helper.py").unlink()
        self.assertNotEqual(revision.runtime_revision(self.root), exported)

    def test_a_staged_release_with_an_unnamed_path_is_refused(self):
        (self.root / "plugins.d").mkdir()
        with self.assertRaisesRegex(SystemExit, "plugins.d"):
            revision.seal(self.root)

    def test_files_added_to_a_running_release_keep_its_revision(self):
        shipped = revision.runtime_revision(self.root)
        self.assertEqual(revision.seal(self.root), shipped)
        for name in ("skills/mine/SKILL.md", "skills/fix/SKILL.md", "tools/package-lock.json",
                     "mcp/wp-server/.env"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("local\n")
            self.assertEqual(revision.runtime_revision(self.root), shipped, name)
        for change in (lambda path: path.write_text("two\n"), Path.unlink):
            change(self.root / "tools/helper.py")
            self.assertNotEqual(revision.runtime_revision(self.root), shipped)


class ChangedFormulaTests(unittest.TestCase):
    """A controller and a remote on either side of the new digest still work."""

    def status(self, local, installed, protocol):
        record = {**sr.remote_mcp_service_record("127.0.0.1", 9174), "runtime_revision": local}
        done = subprocess.CompletedProcess([], 0, (
            f"enabled=enabled\nactive=active\nremote_revision={installed}\n{protocol}"
            "probe_state=complete\nprobe_error=none\n"), "")
        with patch.object(sr, "ssh_run", return_value=done), \
                patch.object(sr, "_remote_mcp_runtime_revision", return_value=local):
            return sr.remote_mcp_service_status({"ssh": "registered", "mcp_service": record})

    def test_the_protocol_decides_not_the_digest(self):
        old, new = previous_revision(ROOT), revision.runtime_revision(ROOT)
        self.assertNotEqual(old, new)
        self.assertRegex(new, r"\A[0-9a-f]{24}\Z")
        declared = f"remote_protocol={local_protocol().encode()}\n"
        for local, installed in ((old, new), (new, old)):
            with self.subTest(local=local):
                status = self.status(local, installed, declared)
                self.assertEqual(status["runtime_revision_state"], "mismatch")
                self.assertEqual(verdict.admitted(status), (True, verdict.COMPATIBLE))
                with patch.dict("os.environ", {verdict.STRICT_ENVIRONMENT: "1"}):
                    self.assertFalse(verdict.admitted(self.status(local, installed, declared))[0])


if __name__ == "__main__":
    unittest.main()
