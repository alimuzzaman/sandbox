"""`sb run` end to end: the real client and runner, with an `ssh` that stays here and a `docker` that runs the command
in a folder made from the overlay's layers."""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sandbox.commands import run as command
from sandbox.quick_run import report, source
from tests.subprocess_support import run_test_process, synthetic_environment

ROOT = Path(__file__).resolve().parents[1]

DRIVER = """
import sys
import sandbox.core._remote as remote
known = {"box": {"ssh": "me@box.test"}}
remote.list_remotes, remote.get_remote = lambda: known, lambda name, **_: known.get(name)
from sandbox.cli import main
main()
"""

SSH = """#!/bin/sh
for last; do :; done
if [ -e "$FAKE/cut" ]; then rm "$FAKE/cut"; ( sleep 2; kill -9 $$ ) >/dev/null 2>&1 & fi
if [ -e "$FAKE/down" ]; then echo "ssh: connect to host box.test: refused" >&2; exit 255; fi
HOME="$FAKE/server" exec sh -c "$last"
"""

DOCKER = r"""#!/usr/bin/env python3
import os, re, shutil, signal, subprocess, sys
fake, args = os.environ["FAKE"], sys.argv[1:]
box = lambda name: os.path.join(fake, "containers", name)
if args[0] in ("kill", "rm"):
    try:
        os.killpg(int(open(box(args[-1])).read()), signal.SIGKILL)
    except (OSError, ValueError):
        pass
    sys.exit(0)
if args[0] != "run":
    sys.exit(0)
options, rest = {}, args[1:]
while rest[0].startswith("-"):
    name = rest.pop(0)
    if name not in ("--rm", "--init"):
        options.setdefault(name, []).append(rest.pop(0))
image, argv = rest[0], rest[1:]
with open(os.path.join(fake, "docker.log"), "a") as log:
    log.write(image + "\t" + "\t".join(args) + "\n")
if "--mount" not in options:
    sys.exit(0)  # The clean-up container.
lower, upper = re.search(r"lowerdir=(.*?),upperdir=(.*?),workdir", options["--mount"][0]).groups()
merged = upper + ".merged"
before = {}
for layer in reversed(lower.split(":")):
    shutil.copytree(layer, merged, symlinks=True, dirs_exist_ok=True)
for parent, _, names in os.walk(merged):
    for name in names:
        path = os.path.join(parent, name)
        before[path] = os.lstat(path).st_mtime_ns
child = subprocess.Popen(argv, cwd=merged + options["--workdir"][0][len("/work"):], start_new_session=True)
name = options["--name"][0]
with open(box(name), "w") as stream:
    stream.write(str(child.pid))
code = child.wait()
for parent, _, names in os.walk(merged):
    for name in names:
        path = os.path.join(parent, name)
        if before.get(path) != os.lstat(path).st_mtime_ns:
            target = upper + path[len(merged):]
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(path, target, follow_symlinks=False)
shutil.rmtree(merged)
sys.exit(137 if code < 0 else code)
"""

COMPOSER = """#!/bin/sh
echo "$@" >> "$FAKE/composer.log"
mkdir -p vendor && echo made > vendor/autoload.php
"""


class Arguments(unittest.TestCase):
    def parse(self, *argv):
        import argparse
        parser = argparse.ArgumentParser()
        command.configure(parser)
        return parser.parse_args(argv)

    def test_a_command_stays_as_given_and_one_quoted_argument_is_a_shell_line(self):
        steps = command.parse_steps(self.parse("--php", "8.3", "--", "ls", "a b", "$(id)"))
        self.assertEqual(steps, [{"name": "run", "image": "php:8.3-cli", "argv": ["ls", "a b", "$(id)"]}])
        steps = command.parse_steps(self.parse("--node", "22", "--", "npm ci && npm test"))
        self.assertEqual(steps, [{"name": "run", "image": "node:22-bookworm", "shell": "npm ci && npm test"}])

    def test_steps_have_their_own_image(self):
        steps = command.parse_steps(self.parse("--php", "8.3", "--step", "a=x=1 y", "--step", "b@php7.4=z",
                                               "--step", "c@wordpress:cli-php8.3=w"))
        self.assertEqual([(step["name"], step["image"], step["shell"]) for step in steps],
                         [("a", "php:8.3-cli", "x=1 y"), ("b", "php:7.4-cli", "z"),
                          ("c", "wordpress:cli-php8.3", "w")])

    def test_what_is_refused(self):
        for argv in (["--php", "8.3"], ["--", "ls"], ["--php", "8;id", "--", "ls"],
                     ["--image", "a b", "--", "ls"], ["--image=--privileged", "--", "ls"],
                     ["--php", "8.3", "--step", "../x=ls"], ["--php", "8.3", "--step", "a=ls", "--step", "A=ls"],
                     ["--php", "8.3", "--step", "install-x=ls"], ["--php", "8.3", "--step", "a@-v=ls"],
                     ["--remote box", "--php", "8.3", "--", "ls"],
                     ["--php", "8.3", "--", "curl", "-H", "Authorization: Bearer abcdefghijklmnop123456"]):
            with self.subTest(argv=argv), self.assertRaises(command.Usage):
                command.parse_steps(self.parse(*argv))
        for value in ("/etc", ""):
            with self.assertRaises(command.Usage):
                command.inner_paths([value], "--get")


class Files(unittest.TestCase):
    def test_environment_files_and_new_credentials_stay_here(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name in ("a.php", ".env", ".env.local", ".env.example", "sub/.env.prod", "sub/service-account.json",
                         "node_modules/x.js"):
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text("x")
            tree = source.collect(root)
            self.assertEqual(sorted(tree.files), [".env.example", "a.php"])
            self.assertEqual(sorted(tree.left_out), [".env", ".env.local", "sub/.env.prod",
                                                     "sub/service-account.json"])


class Result(unittest.TestCase):
    def test_the_failed_step_gets_the_room_and_the_whole_stays_short(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "bad.log").write_text("\n".join(f"line {number}" for number in range(500)))
            Path(folder, "good.log").write_text("OK (12 tests, 30 assertions)\n")
            state = {"id": "1223-000000-abcdef", "exit_code": 3, "result": "finished", "steps": [
                {"name": "good", "status": "done", "exit_code": 0, "seconds": 1.0},
                {"name": "bad", "status": "done", "exit_code": 3, "seconds": 2.0}]}
            text = report.text(state, report.steps(state, Path(folder)), Path(folder), 0)
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertEqual(lines[0], "FAILED: exit 3, run 1223-000000-abcdef")
        self.assertTrue(lines[1].startswith("bad: exit 3"))
        self.assertIn("  line 499", text)
        self.assertIn("OK (12 tests, 30 assertions)", text)


@unittest.skipIf(os.getuid() == 0, "sb run refuses a root login on the remote")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.fake = Path(holder.name).resolve()
        for name in ("bin", "server/testq", "containers", "home"):
            (self.fake / name).mkdir(parents=True)
        for name, text in (("ssh", SSH), ("docker", DOCKER), ("composer", COMPOSER)):
            (self.fake / "bin" / name).write_text(text)
            (self.fake / "bin" / name).chmod(0o755)
        self.server = self.fake / "server/.sandbox-run"
        self.project = self.fake / "shop"
        self.project.mkdir()
        self.git("init", "-q")
        for name, text in (("a.txt", "one\n"), ("old.txt", "old\n"), (".gitignore", "ignored\n")):
            (self.project / name).write_text(text)
        self.git("add", "-A")
        self.env = synthetic_environment({
            "PATH": f"{self.fake}/bin:{os.path.dirname(sys.executable)}:/usr/local/bin:/usr/bin:/bin",
            "HOME": str(self.fake / "home"), "SANDBOX_HOME": str(self.fake / "home/sandbox"),
            "FAKE": str(self.fake), "PYTHONPATH": str(ROOT), "SANDBOX_AUTO_UPDATE": "0"})

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.project), *args], check=True, capture_output=True,
                       env=synthetic_environment({"HOME": str(self.fake / "home")}))

    def sb(self, *args, cwd=None):
        return run_test_process([sys.executable, "-c", DRIVER, "run", "--remote", "box", *args], env=self.env,
                                cwd=cwd or self.project, capture_output=True, text=True, timeout=60)

    def json(self, *args, cwd=None):
        done = self.sb("--json", *args, cwd=cwd)
        self.assertTrue(done.stdout, done.stderr)
        return done.returncode, json.loads(done.stdout), done.stderr

    def log(self, answer, step="run"):
        return Path(answer["folder"], step + ".log").read_text()

    def test_the_current_files_are_there_and_a_run_changes_nobody_elses(self):
        (self.project / "ignored").write_text("x")
        (self.project / "new;touch evil $(id)").write_text("new\n")
        (self.project / ".env").write_text("x")
        code, answer, said = self.json("--php", "8.3", "--",
                                       "ls -A; echo changed > a.txt; cat a.txt; mkdir x; echo y > x/y")
        self.assertEqual((code, answer["ok"]), (0, True), answer)
        self.assertEqual(self.log(answer).splitlines(),
                         [".gitignore", "a.txt", "new;touch evil $(id)", "old.txt", "changed"])
        self.assertIn("sent 4 changed files of shop", said)
        self.assertIn(".env", said)

        (self.project / "old.txt").unlink()
        code, answer, said = self.json("--php", "8.3", "--", "ls; cat a.txt")
        self.assertEqual(self.log(answer).splitlines(), ["a.txt", "new;touch evil $(id)", "one"])
        self.assertIn("sent 0 changed files", said)
        (self.project / "a.txt").write_text("two\n")
        code, answer, said = self.json("--php", "8.3", "--", "cat", "a.txt")
        self.assertEqual(self.log(answer), "two\n")
        self.assertIn("sent 1 changed files", said)
        # Nothing of a finished run stays but its state, logs and files.
        for run in (self.server / "runs").iterdir():
            self.assertFalse((run / "src").exists() or any((run / "layers").glob("*")), run)

    def test_the_container_is_shut_in(self):
        self.json("--php", "8.3", "--", "true")
        started = (self.fake / "docker.log").read_text().splitlines()[0].split("\t")
        self.assertEqual(started[0], "php:8.3-cli")
        joined = " ".join(started)
        for option in (f"--user {os.getuid()}:{os.getgid()}", "--cap-drop ALL", "--rm", "no-new-privileges",
                       "--memory 6g", "--label sb-run.id="):
            self.assertIn(option, joined)
        self.assertNotIn("docker.sock", joined)
        self.assertNotIn("--volume", joined)

    def test_steps_fail_on_their_own_and_files_come_back(self):
        beside = self.fake / "core"
        beside.mkdir()
        (beside / "core.txt").write_text("core\n")
        code, answer, _ = self.json("--php", "8.3", "--with", str(beside), "--get", "out", "--get", "none", "--step",
                                    "good=cat ../core/core.txt; mkdir out; echo report > out/r.txt", "--step",
                                    "bad@php7.4=echo broken here; exit 3")
        self.assertEqual((code, answer["exit_code"], answer["result"]), (3, 3, "finished"))
        self.assertEqual({row["name"]: row["exit_code"] for row in answer["steps"]}, {"good": 0, "bad": 3})
        self.assertEqual(self.log(answer, "good"), "core\n")
        self.assertIn("broken here", [row["digest"] for row in answer["steps"] if row["name"] == "bad"][0])
        self.assertEqual([Path(path).read_text() for path in answer["files"]], ["report\n"])
        self.assertEqual(answer["notes"], ["--get none: nothing was made or changed there"])

    def test_a_cut_connection_neither_ends_nor_repeats_the_run(self):
        (self.fake / "cut").touch()
        code, answer, _ = self.json("--php", "8.3", "--", "echo begin >> $FAKE/count; sleep 4; echo end")
        self.assertEqual((code, self.log(answer)), (0, "end\n"))
        self.assertEqual((self.fake / "count").read_text(), "begin\n")
        self.assertFalse((self.fake / "cut").exists())

    def test_a_remote_that_does_not_answer_is_an_error_with_its_reason(self):
        (self.fake / "down").touch()
        code, answer, _ = self.json("--php", "8.3", "--", "true")
        self.assertEqual(code, 125)
        self.assertIn("refused", answer["error"])

    def test_max_wait_leaves_it_running_and_stop_ends_only_an_own_run(self):
        code, answer, _ = self.json("--php", "8.3", "--max-wait", "1", "--", "echo here; sleep 50")
        self.assertEqual(code, 75)
        self.assertEqual(answer["wait_cmd"], f"sb run --remote box --wait {answer['id']}")
        done = self.sb("--stop", answer["id"], cwd=self.fake / "home")
        self.assertEqual(done.returncode, 125)
        self.assertIn("belongs to another folder", done.stderr)
        code, listed, _ = self.json("--list")
        self.assertEqual([(run["id"], run["yours"]) for run in listed["runs"]], [(answer["id"], True)])
        self.assertEqual(self.json("--stop", answer["id"])[1]["result"], "stopped")
        done = self.sb("--wait", answer["id"])
        self.assertEqual(done.returncode, 143)
        self.assertIn("here", done.stdout)

    def test_ctrl_c_asks_nothing_and_leaves_the_run_going(self):
        process = subprocess.Popen([sys.executable, "-c", DRIVER, "run", "--remote", "box", "--php", "8.3", "--",
                                    "echo early; sleep 4; echo late"], env=self.env, cwd=self.project, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        said = ""
        while "sb run: running" not in said:
            line = process.stderr.readline()
            self.assertTrue(line, said)
            said += line
        process.send_signal(signal.SIGINT)
        answer, _ = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 130)
        run_id = re.search(r"sb run --remote box --wait (\S+)", answer)[1]
        self.assertIn(f"sb run --remote box --stop {run_id}", answer)
        self.assertIn("running", self.sb("--log", run_id).stdout)
        done = self.json("--wait", run_id)
        self.assertEqual((done[0], self.log(done[1])), (0, "early\nlate\n"))

    def test_two_runs_of_one_folder_at_once_do_not_see_each_other(self):
        """Each waits until the other has written its file, so they do overlap."""
        def begin(mine, other):
            return subprocess.Popen(
                [sys.executable, "-c", DRIVER, "run", "--remote", "box", "--json", "--timeout", "20", "--php", "8.3",
                 "--", f"echo {mine} | tee a.txt {mine}.mark; touch $FAKE/{mine}; "
                       f"while [ ! -e $FAKE/{other} ]; do sleep .1; done; cat *.mark a.txt"],
                env=self.env, cwd=self.project, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        runs = {"first": begin("first", "second"), "second": begin("second", "first")}
        for name, process in runs.items():
            answer = json.loads(process.communicate(timeout=60)[0])
            self.assertEqual((process.returncode, self.log(answer)), (0, f"{name}\n" * 3))

    def test_the_time_limit_ends_the_step(self):
        began = time.monotonic()
        code, answer, _ = self.json("--php", "8.3", "--timeout", "1", "--", "sleep 50")
        self.assertEqual(code, 124)
        self.assertIn("--timeout", answer["steps"][0]["note"])
        self.assertLess(time.monotonic() - began, 30)

    def test_a_run_waits_for_a_slot_and_says_who_has_them(self):
        queue = self.fake / "server/testq"
        (queue / "log").write_text("2026-12-23T10:00:00Z slot1 pid=1 /x/hub.sh\n"
                                   "2026-12-23T10:00:01Z slot2 pid=2 /x/php.sh\n")
        held = [open(queue / f"slot{number}.lock", "w") for number in (1, 2)]
        for stream in held:
            self.addCleanup(stream.close)
            fcntl.flock(stream, fcntl.LOCK_EX)
        code, answer, said = self.json("--php", "8.3", "--max-wait", "2", "--", "true")
        self.assertEqual(code, 75)
        self.assertIn("slot 1: /x/hub.sh since", said)
        self.assertFalse((self.fake / "docker.log").exists())
        held[1].close()
        self.assertEqual(self.sb("--wait", answer["id"]).returncode, 0)
        self.assertRegex((queue / "log").read_text(),
                         rf"slot2 pid=\d+ sb-run {answer['id']} shop\n.*slot2 pid=\d+ done rc=0")

    def test_packages_are_installed_again_only_when_the_lock_file_changed(self):
        (self.project / "composer.lock").write_text('{"packages": []}')
        (self.project / "composer.json").write_text("{}")
        def installs():
            code, answer, _ = self.json("--php", "8.3", "--install", "--", "cat vendor/autoload.php")
            self.assertEqual((code, self.log(answer)), (0, "made\n"), answer)
            return len((self.fake / "composer.log").read_text().splitlines())
        self.assertEqual(installs(), 1)
        (self.project / "a.txt").write_text("changed\n")
        self.assertEqual(installs(), 1)
        (self.project / "composer.lock").write_text('{"packages": [], "x": 1}')
        self.assertEqual(installs(), 2)

    def test_clean_up_removes_only_old_folders_of_its_own(self):
        self.json("--php", "8.3", "--", "true")
        run = next((self.server / "runs").iterdir())
        foreign = self.server / "runs/1201-000000-aaaaaa"
        foreign.mkdir()
        old = time.time() - 4 * 86400
        for folder in (run, foreign):
            os.utime(folder, (old, old))
        self.json("--php", "8.3", "--", "sleep 1")
        self.assertFalse(run.exists())
        self.assertTrue(foreign.exists())


class Registration(unittest.TestCase):
    def test_the_guide_names_it_first_for_tests(self):
        done = run_test_process([str(ROOT / "sb"), "guide", "--search", "test"], cwd=ROOT,
                                capture_output=True, text=True)
        self.assertRegex(done.stdout.splitlines()[1], r"(sb|sandbox) run --remote", done.stderr)


if __name__ == "__main__":
    unittest.main()
