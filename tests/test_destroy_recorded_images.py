"""Destroy removes the image ids a target's own build recorded, and only those.

Both halves run as real shell against a fake ``docker`` on PATH: the apply-side
record (``hosting._built_images_record_command``) and the teardown fragment
(``destroy._recorded_images_shell`` plus ``destroy._named_images_shell``).
"""
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import destroy

ID_A = "sha256:" + "a" * 64
ID_B = "sha256:" + "b" * 64
ID_C = "sha256:" + "c" * 64
OWN = shlex.quote("^sandbox-host-site-sandbox-[^:]*:")

FAKE_DOCKER = r"""#!/bin/sh
f="$FAKE"
eval last=\${$#}
case "$1" in
  info|volume|network) exit 0 ;;
  images) cat "$f/images" 2>/dev/null; exit 0 ;;
  ps) [ -e "$f/ps_fail" ] && exit 1
      if [ -e "$f/ps_fail_once" ]; then rm -f "$f/ps_fail_once"; exit 1; fi
      case "$*" in *--filter*|*--format*) exit 0 ;; esac
      cat "$f/ps" 2>/dev/null; exit 0 ;;
  inspect) cat "$f/used" 2>/dev/null; exit 0 ;;
  image) line=$(grep -F -- "$last " "$f/tags" 2>/dev/null | head -1)
         [ -n "$line" ] || exit 1; printf '%s\n' "${line#* }"; exit 0 ;;
  rmi) grep -Fxq -- "$last" "$f/refuse" 2>/dev/null && exit 1
       printf '%s\n' "$last" >> "$f/rmi.log"; exit 0 ;;
esac
exit 2
"""

FAKE_FLOCK = """#!/bin/sh
[ -e "$FAKE/flock_fail" ] && exit 1
exit 0
"""

FAKE_TIMEOUT = """#!/bin/sh
shift 3
exec "$@"
"""


class _Fake(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.fake = self.root / "fake"
        self.bin = self.root / "bin"
        self.fake.mkdir()
        self.bin.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("timeout", FAKE_TIMEOUT), ("flock", FAKE_FLOCK)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.home = self.root / "home"
        self.paths = destroy._paths(str(self.home), "site", "sandbox")
        Path(self.paths["runtime"]).mkdir(parents=True)
        self.record = Path(self.paths["runtime"]) / destroy.BUILT_IMAGES_FILE

    def env(self):
        # A synthetic environment: the fakes, this interpreter, and the system tools.
        python = os.path.dirname(sys.executable)
        return {"PATH": f"{self.bin}:{python}:/usr/bin:/bin", "FAKE": str(self.fake)}

    def tags(self, **refs):
        (self.fake / "tags").write_text("".join(f"{ref} {image}\n" for ref, image in refs.items()))

    def removed(self):
        log = self.fake / "rmi.log"
        return log.read_text().split() if log.exists() else []


class TeardownFragment(_Fake):
    def run_fragment(self, labelled=()):
        own = shlex.quote("^sandbox-host-site-sandbox-[^:]*:")
        script = ("set -u; t=" + shlex.quote("\n".join(labelled)) + "; "
                  + destroy._recorded_images_shell(self.paths) + destroy._named_images_shell(own))
        result = subprocess.run(["sh", "-c", script], env=self.env(), capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return destroy.parse_named_images(result.stdout.splitlines())

    def test_a_proven_recorded_tag_is_removed(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found, {"removed": ["app/web:pr-1"], "kept": []})
        self.assertEqual(self.removed(), ["app/web:pr-1"])

    def test_a_tag_that_moved_to_another_image_is_kept(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_B})
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "moved"}])
        self.assertEqual(self.removed(), [])

    def test_an_image_a_stopped_or_running_container_uses_is_kept(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        (self.fake / "ps").write_text("c1\n")
        (self.fake / "used").write_text(f"{ID_A}\n")
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "shared"}])
        self.assertEqual(self.removed(), [])

    def test_an_image_another_target_recorded_is_kept(self):
        for other_line in (f"app/web:pr-1 {ID_C}\n", f"other/web:pr-2 {ID_A}\n"):
            with self.subTest(other=other_line):
                other = self.home / "runtime" / "hosts" / "other" / "sandbox"
                other.mkdir(parents=True, exist_ok=True)
                (other / destroy.BUILT_IMAGES_FILE).write_text(other_line)
                self.record.write_text(f"app/web:pr-1 {ID_A}\n")
                self.tags(**{"app/web:pr-1": ID_A})
                found = self.run_fragment(["app/web:pr-1"])
                self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "claimed"}])
                self.assertEqual(self.removed(), [])

    def test_a_failed_container_listing_keeps_the_image(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        (self.fake / "ps_fail").write_text("")
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "unlisted"}])
        self.assertEqual(self.removed(), [])

    def test_a_listing_that_fails_once_is_retried(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        (self.fake / "ps_fail_once").write_text("")
        self.assertEqual(self.run_fragment(["app/web:pr-1"])["removed"], ["app/web:pr-1"])

    def test_an_untaken_lock_keeps_the_image(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        (self.fake / "flock_fail").write_text("")
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found, {"removed": [], "kept": [{"ref": "app/web:pr-1", "reason": "unlisted"}]})
        self.assertEqual(self.removed(), [])

    def test_an_unreadable_or_odd_record_of_another_target_keeps_the_image(self):
        def unreadable(path):
            path.write_text(f"app/web:pr-1 {ID_A}\n")
            path.chmod(0)
        cases = {"unreadable": unreadable,
                 "symlink": lambda path: path.symlink_to(self.root / "nowhere"),
                 "directory": lambda path: path.mkdir()}
        for name, make in cases.items():
            with self.subTest(name):
                other = self.home / "runtime" / "hosts" / f"other-{name}" / "sandbox"
                other.mkdir(parents=True)
                path = other / destroy.BUILT_IMAGES_FILE
                make(path)
                try:
                    if name == "unreadable" and os.access(path, os.R_OK):
                        continue  # root reads a mode 000 file
                    self.record.write_text(f"app/web:pr-1 {ID_A}\n")
                    self.tags(**{"app/web:pr-1": ID_A})
                    found = self.run_fragment(["app/web:pr-1"])
                    self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "unlisted"}])
                    self.assertEqual(self.removed(), [])
                finally:
                    if path.is_file() and not path.is_symlink():
                        path.chmod(0o600)
                    shutil.rmtree(other.parent)

    def test_another_record_without_a_final_newline_still_claims_its_last_row(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        hosts = self.home / "runtime" / "hosts"
        for name, body in (("a", f"other/x:1 {ID_B}"), ("b", f"app/web:pr-1 pending\n")):
            directory = hosts / name / "sandbox"
            directory.mkdir(parents=True)
            (directory / destroy.BUILT_IMAGES_FILE).write_text(body)
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "claimed"}])
        self.assertEqual(self.removed(), [])

    def test_a_pending_claim_of_another_target_keeps_the_image(self):
        other = self.home / "runtime" / "hosts" / "other" / "sandbox"
        other.mkdir(parents=True)
        (other / destroy.BUILT_IMAGES_FILE).write_text("app/web:pr-1 pending\n")
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "claimed"}])

    def test_own_pending_rows_and_option_like_tags_are_not_removed(self):
        self.record.write_text(f"app/web:pr-1 pending\n-app:1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A, "-app:1": ID_A})
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found, {"removed": [], "kept": [{"ref": "app/web:pr-1", "reason": "unverified"}]})
        self.assertEqual(self.removed(), [])

    def test_a_lock_file_that_cannot_be_opened_keeps_every_tag(self):
        (self.home / "runtime" / "hosts" / destroy.BUILT_IMAGES_LOCK).mkdir(parents=True)
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found, {"removed": [], "kept": [{"ref": "app/web:pr-1", "reason": "unlisted"}]})
        self.assertEqual(self.removed(), [])

    def test_a_refused_removal_is_reported(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        (self.fake / "refuse").write_text("app/web:pr-1\n")
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found["kept"], [{"ref": "app/web:pr-1", "reason": "refused"}])

    def test_unrecorded_labelled_tags_stay_unproven(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A, "shared/base:1": ID_B})
        found = self.run_fragment(["app/web:pr-1", "shared/base:1", "sandbox-host-site-sandbox-web:latest"])
        self.assertEqual(found, {"removed": ["app/web:pr-1"],
                                 "kept": [{"ref": "shared/base:1", "reason": "unverified"}]})
        self.assertEqual(self.removed(), ["app/web:pr-1"])

    def test_without_a_record_every_labelled_tag_stays(self):
        self.tags(**{"app/web:pr-1": ID_A})
        found = self.run_fragment(["app/web:pr-1"])
        self.assertEqual(found, {"removed": [], "kept": [{"ref": "app/web:pr-1", "reason": "unverified"}]})
        self.assertEqual(self.removed(), [])

    def test_a_symlinked_record_is_ignored(self):
        real = self.root / "elsewhere"
        real.write_text(f"app/web:pr-1 {ID_A}\n")
        self.record.symlink_to(real)
        self.tags(**{"app/web:pr-1": ID_A})
        self.assertEqual(self.run_fragment(["app/web:pr-1"])["removed"], [])
        self.assertEqual(self.removed(), [])

    def test_malformed_lines_and_gone_tags_do_nothing(self):
        self.record.write_text(f"bad;ref {ID_A}\napp/web:pr-1 not-an-id\napp/gone:1 {ID_B}\n")
        self.tags()
        self.assertEqual(self.run_fragment([]), {"removed": [], "kept": []})
        self.assertEqual(self.removed(), [])


class FullTeardown(_Fake):
    def test_the_teardown_script_removes_recorded_tags_and_reports_the_rest_once(self):
        name = destroy.compose_name("site", "sandbox")
        self.tags(**{"app/web:pr-1": ID_A, "shared/base:1": ID_B})
        (self.fake / "images").write_text("app/web:pr-1\nshared/base:1\n")
        for shell in ("sh", "bash"):
            with self.subTest(shell):
                # A completed teardown removes the runtime dir, record included.
                Path(self.paths["runtime"]).mkdir(parents=True, exist_ok=True)
                self.record.write_text(f"app/web:pr-1 {ID_A}\n")
                (self.fake / "rmi.log").unlink(missing_ok=True)
                result = subprocess.run(
                    [shell, "-c", destroy._remote_teardown_command(name, self.paths, remove_source=False)],
                    env=self.env(), capture_output=True, text=True, timeout=120)
                found = destroy.parse_named_images(result.stdout.splitlines())
                self.assertEqual(found, {"removed": ["app/web:pr-1"],
                                         "kept": [{"ref": "shared/base:1", "reason": "unverified"}]},
                                 result.stdout + result.stderr)
                self.assertEqual(self.removed(), ["app/web:pr-1"])


class ReaperInventory(unittest.TestCase):
    def test_recorded_tags_become_named_image_intents_once(self):
        from types import SimpleNamespace
        from sandbox.hosting.lifetime import reaper
        out = ("named_image=app/web:pr-1\nrecorded_image=app/web:pr-1\nrecorded_labelled=app/web:pr-1\n"
               "recorded_image=other/web:pr-1\ndone=1\n")
        commands = []

        def runner(command, _timeout):
            commands.append(command)
            return SimpleNamespace(returncode=0, stdout=out)
        paths = destroy._paths("/home/u/sandbox", "site", "sandbox")
        found = reaper._inventory("sandbox-host-site-sandbox", paths, "/etc/nginx/x.conf", [], runner)
        self.assertEqual(found["named_image"], ["app/web:pr-1", "other/web:pr-1"])
        self.assertIn("recorded_image=", commands[0])


class DryRunProbe(_Fake):
    def test_names_only_recorded_tags_that_still_resolve_to_their_id(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\napp/api:pr-1 {ID_B}\napp/gone:1 {ID_C}\n")
        self.tags(**{"app/web:pr-1": ID_A, "app/api:pr-1": ID_C})
        result = subprocess.run(["sh", "-c", "set -u; " + destroy._recorded_probe_shell(self.paths, OWN)],
                                env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["recorded_image=app/web:pr-1"])

    def test_skips_a_recorded_tag_that_is_also_an_owned_default_name(self):
        self.record.write_text(f"sandbox-host-site-sandbox-web:latest {ID_A}\napp/web:pr-1 {ID_B}\n")
        self.tags(**{"sandbox-host-site-sandbox-web:latest": ID_A, "app/web:pr-1": ID_B})
        script = "set -u; t='sandbox-host-site-sandbox-web:latest'; " + destroy._recorded_probe_shell(self.paths, OWN)
        result = subprocess.run(["sh", "-c", script], env=self.env(), capture_output=True, text=True,
                                timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["recorded_image=app/web:pr-1"])

    def test_marks_recorded_tags_that_are_also_labelled(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        self.tags(**{"app/web:pr-1": ID_A})
        script = "set -u; t='app/web:pr-1'; " + destroy._recorded_probe_shell(self.paths, OWN)
        result = subprocess.run(["sh", "-c", script], env=self.env(), capture_output=True, text=True,
                                timeout=60)
        found = destroy.parse_probe(
            "containers=0\nvolumes=0\nnetworks=0\nimages=0\nretained_images=2\nretained_untagged=0\n"
            "runtime_kb=0\nsource_kb=0\nroute=0\ncerts=0\nretained_image=app/web:pr-1\n"
            "retained_image=shared/base:1\n" + result.stdout)
        self.assertEqual((found["recorded_images"], found["recorded_labelled"]), (1, 1))
        text = destroy._named_plan_text(found)
        self.assertIn("1 image tags this target built", text)
        self.assertIn("kept 1 labelled images with other names (not proven ours): shared/base:1", text)


class RecordStep(unittest.TestCase):
    def test_a_failed_record_step_never_fails_the_apply_and_says_so(self):
        from unittest.mock import patch
        progress = []
        with patch.object(hosting_cmd, "_remote_checked", side_effect=RuntimeError("ssh failed")):
            hosting_cmd._record_built_images({}, "docker compose", ["web"], "/srv/runtime", progress.append)
        self.assertEqual(progress, ["built image record skipped; destroy will keep the images it "
                                    "could not record"])

    def test_a_claim_that_could_not_take_the_lock_refuses_the_apply(self):
        from unittest.mock import patch
        with patch.object(hosting_cmd, "_remote_checked", return_value="claim refused: the image lock stayed busy\n"):
            with self.assertRaisesRegex(RuntimeError, "image claim refused"):
                hosting_cmd._record_built_images({}, "docker compose", ["web"], "/srv/runtime", mode="claim")

    def test_an_unlocked_record_write_is_reported(self):
        from unittest.mock import patch
        progress = []
        with patch.object(hosting_cmd, "_remote_checked",
                          return_value="pending 1 image tags; written without the lock\n"):
            hosting_cmd._record_built_images({}, "docker compose", ["web"], "/srv/runtime", progress.append,
                                             mode="pending")
        self.assertEqual(len(progress), 1)
        self.assertIn("written without the lock", progress[0])

    def test_a_quiet_record_step_prints_nothing(self):
        from unittest.mock import patch
        progress = []
        with patch.object(hosting_cmd, "_remote_checked", return_value="record 1 image tags\n"):
            hosting_cmd._record_built_images({}, "docker compose", ["web"], "/srv/runtime", progress.append)
        self.assertEqual(progress, [])


class ApplyRecord(_Fake):
    def run_record(self, model: str, services, mode="record"):
        config = self.root / "config.json"
        config.write_text(model)
        prefix = f"cat {shlex.quote(str(config))} && true"
        command = hosting_cmd._built_images_record_command(prefix, services, self.paths["runtime"],
                                                           mode=mode)
        result = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_records_built_named_images_of_the_services_and_their_dependencies(self):
        model = ('{"services": {'
                 '"web": {"build": {}, "image": "app/web:pr-1", "depends_on": {"api": {}}},'
                 '"api": {"build": {}, "image": "app/api"},'
                 '"db": {"image": "mysql:8"},'
                 '"default": {"build": {}},'
                 '"other": {"build": {}, "image": "app/other:1"}}}')
        self.tags(**{"app/web:pr-1": ID_A, "app/api:latest": ID_B, "app/other:1": ID_C})
        output = self.run_record(model, ["web"])
        self.assertIn("record 2 image tags", output)
        self.assertEqual(self.record.read_text(), f"app/api:latest {ID_B}\napp/web:pr-1 {ID_A}\n")
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)

    def test_a_rebuild_updates_its_tag_and_keeps_earlier_rows(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\napp/init:pr-1 {ID_C}\n")
        self.tags(**{"app/web:pr-1": ID_B})
        self.run_record('{"services": {"web": {"build": {}, "image": "app/web:pr-1"}}}', ["web"])
        # This build's tags come first, so the 64-row limit never drops them.
        self.assertEqual(self.record.read_text(), f"app/web:pr-1 {ID_B}\napp/init:pr-1 {ID_C}\n")

    def test_pending_claims_the_tags_a_build_will_write_without_losing_ids(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        model = ('{"services": {"web": {"build": {}, "image": "app/web:pr-1", "depends_on": ["api"]},'
                 '"api": {"build": {}, "image": "docker.io/library/api:2"}, "db": {"image": "mysql:8"}}}')
        output = self.run_record(model, ["web"], mode="pending")
        self.assertIn("pending 2 image tags", output)
        self.assertEqual(self.record.read_text(), f"api:2 pending\napp/web:pr-1 {ID_A}\n")
        self.assertTrue((self.home / "runtime" / "hosts" / destroy.BUILT_IMAGES_LOCK).exists())

    def test_claim_records_every_image_a_no_build_target_uses(self):
        model = '{"services": {"web": {"image": "app/web:pr-1"}, "db": {"image": "docker.io/mysql"}}}'
        self.run_record(model, ["web", "db"], mode="claim")
        self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\nmysql:latest pending\n")

    def test_a_tag_that_cannot_be_inspected_stays_a_pending_claim(self):
        self.record.write_text("app/web:pr-1 pending\n")
        self.tags()
        output = self.run_record('{"services": {"web": {"build": {}, "image": "app/web:pr-1"}}}', ["web"])
        self.assertIn("record 0 image tags; skipped: app/web:pr-1 not inspectable", output)
        self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\n")

    def test_pending_also_claims_images_the_services_use_without_building(self):
        model = ('{"services": {"web": {"build": {}, "image": "app/web:pr-1", "depends_on": {"worker": {}}},'
                 '"worker": {"image": "other/worker:pr-2"}}}')
        self.run_record(model, ["web"], mode="pending")
        self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\nother/worker:pr-2 pending\n")
        self.tags(**{"app/web:pr-1": ID_A, "other/worker:pr-2": ID_B})
        self.run_record(model, ["web"])
        # Only the built tag gets an id; the used one stays a claim.
        self.assertEqual(self.record.read_text(), f"app/web:pr-1 {ID_A}\nother/worker:pr-2 pending\n")

    def test_this_runs_tags_survive_the_row_limit(self):
        self.record.write_text("".join(f"aaa/old{i:02d}:1 {ID_C}\n" for i in range(70)))
        self.tags(**{"zzz/web:pr-1": ID_A})
        self.run_record('{"services": {"web": {"build": {}, "image": "zzz/web:pr-1"}}}', ["web"])
        rows = self.record.read_text().splitlines()
        self.assertEqual(len(rows), 64)
        self.assertEqual(rows[0], f"zzz/web:pr-1 {ID_A}")

    def test_a_busy_lock_refuses_a_claim_but_not_a_pending_write(self):
        import fcntl
        lock = self.home / "runtime" / "hosts" / destroy.BUILT_IMAGES_LOCK
        model = '{"services": {"web": {"build": {}, "image": "app/web:pr-1"}}}'
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            config = self.root / "config.json"
            config.write_text(model)
            prefix = f"cat {shlex.quote(str(config))} && true"
            for mode, expected in (("claim", "claim refused"), ("pending", "written without the lock")):
                with self.subTest(mode=mode):
                    command = hosting_cmd._built_images_record_command(
                        prefix, ["web"], self.paths["runtime"], mode=mode)
                    self.assertIn("time.monotonic()+60", command)
                    command = command.replace("time.monotonic()+60", "time.monotonic()+1")
                    result = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                                            text=True, timeout=60)
                    self.assertIn(expected, result.stdout)
                    if mode == "claim":
                        self.assertFalse(self.record.exists())
        self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\n")

    def test_docker_hub_spellings_of_one_tag_are_recorded_alike(self):
        model = ('{"services": {"a": {"image": "index.docker.io/foo"}, "b": {"image": "library/bar:2"},'
                 '"c": {"image": "docker.io/library/baz"}, "d": {"image": "library/x/y:1"}}}')
        self.run_record(model, ["a", "b", "c", "d"], mode="claim")
        self.assertEqual(self.record.read_text(),
                         "bar:2 pending\nbaz:latest pending\nfoo:latest pending\nlibrary/x/y:1 pending\n")

    def test_local_images_claim_records_verified_delivered_ids_and_destroy_removes_them(self):
        self.record.write_text("app/web:pr-1 pending\n")
        model = ('{"services": {"web": {"image": "app/web:pr-1"},'
                 '"db": {"image": "docker.io/library/mysql:8@' + ID_B + '"}}}')
        self.tags(**{"app/web:pr-1": ID_A, "mysql:8@" + ID_B: ID_B})
        config = self.root / "config.json"
        config.write_text(model)
        prefix = f"cat {shlex.quote(str(config))} && true"
        command = hosting_cmd._built_images_record_command(
            prefix, ["web", "db"], self.paths["runtime"],
            mode="claim", recorded_images={"app/web:pr-1": ID_A})
        result = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.record.read_text(), f"app/web:pr-1 {ID_A}\nmysql:8@{ID_B} pending\n")

        own = shlex.quote("^sandbox-host-site-sandbox-[^:]*:")
        script = ("set -u; t=" + shlex.quote(f"app/web:pr-1\nmysql:8@{ID_B}") + "; "
                  + destroy._recorded_images_shell(self.paths) + destroy._named_images_shell(own))
        teardown = subprocess.run(["sh", "-c", script], env=self.env(), capture_output=True,
                                  text=True, timeout=60)
        self.assertEqual(teardown.returncode, 0, teardown.stderr)
        found = destroy.parse_named_images(teardown.stdout.splitlines())
        self.assertEqual(found, {"removed": ["app/web:pr-1"],
                                 "kept": [{"ref": f"mysql:8@{ID_B}", "reason": "unverified"}]})
        self.assertEqual(self.removed(), ["app/web:pr-1"])

    def test_local_images_claim_downgrades_to_pending_on_id_mismatch_or_missing_image(self):
        config = self.root / "config.json"
        config.write_text('{"services": {"web": {"image": "app/web:pr-1"}}}')
        prefix = f"cat {shlex.quote(str(config))} && true"
        for case, live_tags, fragment in (
            ("mismatch", {"app/web:pr-1": ID_B}, "id mismatch"),
            ("missing", {}, "not inspectable"),
        ):
            with self.subTest(case=case):
                self.record.write_text(f"app/web:pr-1 {ID_C}\n")
                self.tags(**live_tags)
                command = hosting_cmd._built_images_record_command(
                    prefix, ["web"], self.paths["runtime"],
                    mode="claim", recorded_images={"app/web:pr-1": ID_A})
                result = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(fragment, result.stdout)
                self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\n")

    def test_local_images_claim_refuses_busy_lock_ignores_extra_refs_and_respects_other_claim(self):
        import fcntl
        lock = self.home / "runtime" / "hosts" / destroy.BUILT_IMAGES_LOCK
        config = self.root / "config.json"
        config.write_text('{"services": {"web": {"image": "app/web:pr-1"}}}')
        prefix = f"cat {shlex.quote(str(config))} && true"
        self.tags(**{"app/web:pr-1": ID_A, "unrelated/img:1": ID_B})

        # Busy lock still refuses claim even with recorded_images.
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            command = hosting_cmd._built_images_record_command(
                prefix, ["web"], self.paths["runtime"],
                mode="claim", recorded_images={"app/web:pr-1": ID_A})
            command = command.replace("time.monotonic()+60", "time.monotonic()+1")
            refused = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                                     text=True, timeout=60)
            self.assertIn("claim refused", refused.stdout)
            self.assertFalse(self.record.exists())

        # Extra ref outside Compose closure is never written; shared image claimed elsewhere stays kept.
        command = hosting_cmd._built_images_record_command(
            prefix, ["web"], self.paths["runtime"],
            mode="claim", recorded_images={"app/web:pr-1": ID_A, "unrelated/img:1": ID_B})
        ok = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                            text=True, timeout=60)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self.record.read_text(), f"app/web:pr-1 {ID_A}\n")

        other = self.home / "runtime" / "hosts" / "other" / "sandbox"
        other.mkdir(parents=True)
        (other / destroy.BUILT_IMAGES_FILE).write_text("app/web:pr-1 pending\n")
        own = shlex.quote("^sandbox-host-site-sandbox-[^:]*:")
        script = ("set -u; t='app/web:pr-1'; "
                  + destroy._recorded_images_shell(self.paths) + destroy._named_images_shell(own))
        teardown = subprocess.run(["sh", "-c", script], env=self.env(), capture_output=True,
                                  text=True, timeout=60)
        self.assertEqual(destroy.parse_named_images(teardown.stdout.splitlines()),
                         {"removed": [], "kept": [{"ref": "app/web:pr-1", "reason": "claimed"}]})
        self.assertEqual(self.removed(), [])

    def test_local_images_claim_drops_ambiguous_spellings_and_handles_invalid_payload_and_mode_guard(self):
        config = self.root / "config.json"
        config.write_text('{"services": {"web": {"image": "app/web:pr-1"}}}')
        prefix = f"cat {shlex.quote(str(config))} && true"
        self.tags(**{"app/web:pr-1": ID_A})

        for bad_mode in ("record", "pending"):
            with self.subTest(bad_mode=bad_mode), self.assertRaises(ValueError):
                hosting_cmd._built_images_record_command(
                    prefix, ["web"], self.paths["runtime"],
                    mode=bad_mode, recorded_images={"app/web:pr-1": ID_A})

        command = hosting_cmd._built_images_record_command(
            prefix, ["web"], self.paths["runtime"],
            mode="claim", recorded_images={"app/web:pr-1": ID_A, "docker.io/app/web:pr-1": ID_B})
        ambiguous = subprocess.run(["sh", "-c", command], env=self.env(), capture_output=True,
                                   text=True, timeout=60)
        self.assertEqual(ambiguous.returncode, 0, ambiguous.stderr)
        self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\n")

        self.record.unlink()
        command = hosting_cmd._built_images_record_command(
            prefix, ["web"], self.paths["runtime"],
            mode="claim", recorded_images={"placeholder": "x"})
        placeholder_arg = shlex.quote('{"placeholder":"x"}')
        self.assertEqual(command.count(placeholder_arg), 1)
        malformed = command.replace(placeholder_arg, shlex.quote("not-json"))
        fallback = subprocess.run(["sh", "-c", malformed], env=self.env(), capture_output=True,
                                  text=True, timeout=60)
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertIn("invalid delivered image map", fallback.stdout)
        self.assertEqual(self.record.read_text(), "app/web:pr-1 pending\n")

    def test_an_unavailable_model_changes_nothing_and_succeeds(self):
        self.record.write_text(f"app/web:pr-1 {ID_A}\n")
        output = self.run_record("not json", ["web"])
        self.assertIn("built image record skipped", output)
        self.assertEqual(self.record.read_text(), f"app/web:pr-1 {ID_A}\n")


if __name__ == "__main__":
    unittest.main()
