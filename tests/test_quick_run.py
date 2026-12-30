"""`sb run` end to end: the real client and runner, with an `ssh` that stays here and a `docker` that runs the command
in a folder made from the overlay's layers."""
from __future__ import annotations

import fcntl
import gzip
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from sandbox.commands import run as command
from sandbox.quick_run import client, report, runner, source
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
if [ -e "$FAKE/slow" ]; then exec sleep 30; fi
if [ -e "$FAKE/down" ]; then echo "ssh: connect to host box.test: refused" >&2; exit 255; fi
if [ -e "$FAKE/upload-mode" ]; then exec "$FAKE/bin/upload-proxy" "$last"; fi
HOME="$FAKE/server" exec sh -c "$last"
"""

UPLOAD_PROXY = """#!/usr/bin/env python3
import json, shutil, subprocess, sys, time
from pathlib import Path
from tests.subprocess_support import synthetic_environment

fake = Path(__file__).resolve().parents[1]
flag = fake / "upload-mode"
mode = flag.read_text()
flag.unlink()
runner = subprocess.Popen(["sh", "-c", sys.argv[-1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env=synthetic_environment({
                              "HOME": str(fake / "server"), "FAKE": str(fake),
                              "PATH": f"{fake}/bin:{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin",
                          }))
for _ in range(2):
    length = sys.stdin.buffer.readline()
    runner.stdin.write(length + sys.stdin.buffer.read(int(length)))
    runner.stdin.flush()
while line := runner.stdout.readline():
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
    if json.loads(line)["event"] == "want":
        break
else:
    sys.exit(runner.wait())
if mode == "block":
    time.sleep(10)
    sys.exit(0)
upload = sys.stdin.buffer.read()
if mode == "stall-reply":
    time.sleep(10)
    sys.exit(0)
runner.stdin.write(upload[:-4] if mode == "truncate" else upload)
runner.stdin.close()
if mode == "truncate":
    shutil.copyfileobj(runner.stdout, sys.stdout.buffer)
    sys.exit(runner.wait())
"""

DOCKER = r"""#!/usr/bin/env python3
import os, re, shutil, signal, subprocess, sys, time
fake, args = os.environ["FAKE"], sys.argv[1:]
box = lambda name: os.path.join(fake, "containers", name)
cold = os.path.join(fake, "cold-create")
cold_pid = os.path.join(fake, "cold-create-pid")
cold_release = os.path.join(fake, "cold-create-release")
if os.path.exists(os.path.join(fake, "docker-broken")):
    if args[0] != "run" and open(os.path.join(fake, "docker-broken")).read() in " ".join(args):
        sys.exit(1)  # It does not answer for this run.
if args[0] == "create" and os.path.exists(cold):
    with open(cold_pid + ".tmp", "w") as marker:
        marker.write(str(os.getpid()))
    os.replace(cold_pid + ".tmp", cold_pid)
    while not os.path.exists(cold_release):
        time.sleep(.02)
    open(box(args[args.index("--name") + 1]), "w").close()
    sys.exit(0)
if args[0] in ("kill", "rm"):
    for name in args[1:]:
        try:
            if not name.endswith("-identity"):
                os.killpg(int(open(box(name)).read()), signal.SIGKILL)
            os.unlink(box(name))
        except (OSError, ValueError):
            pass
    sys.exit(0)
if args[0] == "ps":
    if os.path.exists(cold_pid):
        try:
            os.kill(int(open(cold_pid).read()), 0)
        except ProcessLookupError:
            pass
        else:
            open(os.path.join(fake, "swept-while-creating"), "w").close()
            open(cold_release, "w").close()
    run = args[-1].split("=")[-1]
    print("\n".join(name for name in os.listdir(box("")) if name.startswith("sb-run-" + run)))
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
child = subprocess.Popen(argv, cwd=merged + options["--workdir"][0][len("/work"):], start_new_session=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # Its output ends with this process.
title = options["--name"][0]
with open(box(title), "w") as stream:
    stream.write(str(child.pid))
while data := child.stdout.read1(1 << 16):
    sys.stdout.buffer.write(data)
    sys.stdout.flush()
code = child.wait()
if os.path.exists(box(title)):
    os.unlink(box(title))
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

    def test_a_secret_inside_a_shell_line_is_seen_as_in_an_argv(self):
        for argv in (["--step", "a=tool --password hunter2pass"], ["--", "tool --password hunter2pass; ls"],
                     ["--", "sh", "-c", "tool --password hunter2pass"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(command.Usage, "secret"):
                command.parse_steps(self.parse("--php", "8.3", *argv))
        command.parse_steps(self.parse("--php", "8.3", "--step", "a=echo 'an open quote"))

    def test_get_ends_in_a_sent_folder(self):
        command.check_inside(["out", ".", "../core/out", "a/../b"], ["shop", "core"])
        for path in ("..", "../other/x", "../../etc", "out/../../other"):
            with self.subTest(path=path), self.assertRaises(command.Usage):
                command.check_inside([path], ["shop", "core"])


class Files(unittest.TestCase):
    def test_environment_files_and_new_credentials_stay_here(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            logins = [".npmrc", ".netrc", ".pypirc", "sub/auth.json", "sub/service-account.json"]
            for name in ("a.php", ".env", ".env.local", ".env.example", "sub/.env.prod", *logins, "node_modules/x.js"):
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text("x")
            tree = source.collect(root)
            self.assertEqual(sorted(tree.files), [".env.example", "a.php"])
            self.assertEqual(sorted(tree.left_out), sorted([".env", ".env.local", "sub/.env.prod", *logins]))

    def test_a_file_behind_a_linked_folder_is_deleted_as_for_git(self):
        with tempfile.TemporaryDirectory() as folder:
            root, outside = Path(folder).resolve() / "shop", Path(folder).resolve() / "outside"
            for place in (root / "dir", outside):
                place.mkdir(parents=True)
                (place / "a.txt").write_text(place.name)
            for args in (["init", "-q"], ["add", "-A"]):
                subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                               env=synthetic_environment({"HOME": folder}))
            tree = source.collect(root)
            self.assertEqual(list(tree.files), ["dir/a.txt"])
            (root / "dir/a.txt").unlink()
            (root / "dir").rmdir()
            (root / "dir").symlink_to(outside)
            self.assertEqual({path: entry[0] for path, entry in source.collect(root).files.items()}, {"dir": "link"})

            sent = []  # The folder became a link after the files were listed.
            channel = mock.Mock(write=lambda data: sent.append(data) or len(data))
            client.upload(channel, [tree], [["dir/a.txt"]])
            self.assertIn(b'"gone": true', gzip.decompress(b"".join(sent)))

    def test_the_remote_gets_only_files_from_the_list(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "shop"
            root.mkdir()
            (root / "a.txt").write_text("a")
            (root / ".env").write_text("key")
            (root / "link").symlink_to("a.txt")
            (root.parent / "key").write_text("key")
            tree = source.collect(root)
            for path in ("../key", ".env", "link", str(root.parent / "key")):
                sent = []
                channel = mock.Mock(write=lambda data: sent.append(data) or len(data))
                with self.subTest(path=path), self.assertRaisesRegex(client.RunError, "not in the list"):
                    client.upload(channel, [tree], [[path]])


class Result(unittest.TestCase):
    def text(self, state, folder):
        return report.text({"id": state["id"], "result": state["result"], "exit_code": report.exit_code(state),
                            "steps": report.steps(state, Path(folder)), "notes": [], "folder": str(folder),
                            "files": []})

    def test_the_failed_step_gets_the_room_and_the_whole_stays_short(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "bad.log").write_text("\n".join(f"line {number}" for number in range(500)))
            Path(folder, "good.log").write_text("OK (12 tests, 30 assertions)\n")
            state = {"id": "1223-000000-abcdef", "exit_code": 3, "result": "finished", "steps": [
                {"name": "good", "status": "done", "exit_code": 0, "seconds": 1.0},
                {"name": "bad", "status": "done", "exit_code": 3, "seconds": 2.0}]}
            text = self.text(state, folder)
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertEqual(lines[0], "FAILED: exit 3, run 1223-000000-abcdef")
        self.assertTrue(lines[1].startswith("bad: exit 3"))
        self.assertIn("  line 499", text)
        self.assertIn("OK (12 tests, 30 assertions)", text)


    def test_zero_needs_a_recorded_zero_of_every_step(self):
        def code(code, *steps, result="finished"):
            return report.exit_code({"exit_code": code, "result": result, "steps": [
                {"name": "a", "status": "done", **step} for step in steps]})
        self.assertEqual(code(0, {"exit_code": 0}), 0)
        self.assertEqual(code(0, {"exit_code": 0}, {"exit_code": -9}), 125)
        self.assertEqual(code(0, {"exit_code": 0}, {}), 125)
        self.assertEqual(code(0), 125)
        self.assertEqual(code(0, {"exit_code": 0}, result="lost"), 125)
        self.assertEqual(code(-9, {"exit_code": 0}), 125)
        self.assertEqual(code(None, {"exit_code": 0}), 125)
        for steps, expected in (([0, 0], 0), ([0, 3], 3), ([0, -9], 125), ([0, None], 125), ([], 125),
                                ([1, None], 125)):
            self.assertEqual(runner.worst([{"exit_code": step} for step in steps]), expected, steps)

    def test_a_step_of_a_lost_run_did_run(self):
        state = {"id": "x", "exit_code": 125, "result": "lost", "steps": [{"name": "a", "status": "running"},
                                                                          {"name": "b", "status": "waiting"}]}
        shown = self.text(state, "/nowhere")
        self.assertIn("a: has no result\nb: did not run", shown)

    def test_a_step_that_asked_git_is_told_that_git_is_not_sent(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "a.log").write_text("fatal: not a git repository (or any of the parent directories): .git\n")
            state = {"steps": [{"name": "a", "status": "done", "exit_code": 128}]}
            self.assertIn(".git is not sent", report.steps(state, Path(folder))[0]["note"])
            state["steps"][0]["exit_code"] = 0
            self.assertNotIn("note", report.steps(state, Path(folder))[0])


class Connection(unittest.TestCase):
    def test_a_greeting_is_no_progress(self):
        clock = [0.0]

        class Greets:
            def __init__(self, *_args):
                self.left = [{"event": "hello"}, {"event": "state", "state": {"id": "x"}}]

            def event(self):
                if not self.left:
                    raise client.ConnectionLost("cut")
                return self.left.pop(0)

            def close(self):
                clock[0] += 5
        with mock.patch.object(client, "Channel", Greets), mock.patch.object(client, "time", mock.Mock(
                monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))):
            with self.assertRaises(client.ConnectionLost):
                client.follow({}, "x", started=True, folder=Path("/nowhere"), on_state=lambda _state: clock[0] < 5000
                              or self.fail("it goes on for ever"))
        self.assertLess(clock[0], 700)

    def test_max_wait_holds_while_data_is_sent_and_fetched(self):
        channel = object.__new__(client.Channel)
        channel.buffer, channel.errors = b"", tempfile.TemporaryFile()
        channel.process = subprocess.Popen(["sleep", "30"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(channel.process.wait)
        self.addCleanup(channel.close)
        os.set_blocking(channel.process.stdin.fileno(), False)
        for act in (lambda: channel.write(b"x" * 10_000_000), channel.read, channel.event):
            began = time.monotonic()
            channel.until = began + .3
            with self.assertRaises(client.WaitOver):
                act()
            self.assertLess(time.monotonic() - began, 5)

    def test_nothing_is_written_through_a_link(self):
        with tempfile.TemporaryDirectory() as folder:
            run, outside = Path(folder, "run"), Path(folder, "outside")
            run.mkdir()
            outside.mkdir()
            (run / "files").symlink_to(outside)
            with self.assertRaisesRegex(client.RunError, "is a link"):
                client._place(run, "files/a/b.txt")
            self.assertEqual(list(outside.iterdir()), [])


class Server(unittest.TestCase):
    """Parts of the runner that the end-to-end tests cannot see from outside."""

    @mock.patch.object(runner.os, "getuid", return_value=1000)
    def test_first_run_rechecks_ownership_after_a_peer_creates_the_root(self, _uid):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home).resolve() / ".sandbox-run"
            marker = root / runner.MARKER
            exists = os.path.exists
            raced = False

            def initialize_after_lookup(path):
                nonlocal raced
                present = exists(path)
                if not raced and path == str(marker):
                    raced = True
                    runner.prepare_root()
                return present

            with mock.patch.object(runner, "ROOT", str(root)), mock.patch.object(
                runner, "QUEUE", str(root.parent / "testq"),
            ):
                with mock.patch.object(os.path, "exists", side_effect=initialize_after_lookup):
                    runner.prepare_root()
                self.assertTrue(raced)
                self.assertTrue(marker.is_file())
                marker.unlink()
                with self.assertRaisesRegex(runner.Refused, "not made by sb run"):
                    runner.prepare_root()
                self.assertFalse(marker.exists())

    def test_progress_reports_changed_holders_once(self):
        progress = command.Progress()
        with mock.patch.object(command, "say") as say:
            for name in ("old", "old", "new", "new"):
                progress({"status": "queued", "waiting_for": [name]})
            progress({"status": "running", "waiting_for": None})
        self.assertEqual(say.call_args_list, [
            mock.call("waiting for a free slot; old"), mock.call("waiting for a free slot; new"),
            mock.call("running")])

    def request(self, **changes):
        return {"trees": [{"key": "0" * 32, "name": "shop", "install": ["."]},
                          {"key": "1" * 32, "name": "core", "install": ["."]}],
                "get": [], "steps": [{"name": "run"}], **changes}

    def test_the_runner_refuses_paths_outside_the_sent_folders_itself(self):
        runner.check_request(self.request(get=["../core/x", "."]))
        for get in ("..", "../other", "/etc/passwd", "a/../../../x"):
            with self.subTest(get=get), self.assertRaises(runner.Refused):
                runner.check_request(self.request(get=[get]))
        for folder in ("..", "../core", "/etc", "a/../.."):
            request = self.request()
            request["trees"][0]["install"] = [folder]
            with self.subTest(install=folder), self.assertRaises(runner.Refused):
                runner.check_request(request)

    def test_a_path_through_a_link_is_not_followed(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "real/sub").mkdir(parents=True)
            Path(folder, "real/composer.json").write_text('{"secret": 1}')
            Path(folder, "link").symlink_to(Path(folder, "real"))
            Path(folder, "linked.json").symlink_to(Path(folder, "real/composer.json"))
            self.assertTrue(runner.own_path(folder, "real/sub"))
            for path in ("link/sub", "link", "../x", "/etc", "real/../../x"):
                self.assertIsNone(runner.own_path(folder, path), path)
            self.assertEqual(runner.read_own(os.path.join(folder, "linked.json")), {})

    def test_a_submission_id_can_only_be_reserved_once(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(runner, "ROOT", folder), \
                mock.patch.object(runner, "prepare_root"), mock.patch.object(runner, "MIN_FREE_BYTES", 0), \
                mock.patch.object(runner, "watch"), mock.patch.object(runner, "emit"), \
                mock.patch.object(runner, "receive", side_effect=EOFError("cut")):
            for name in ("runs", "locks", "trees"):
                Path(folder, name).mkdir()
            run_id = "1229-000001-abcdef"
            request = self.request(id=run_id)
            for tree in request["trees"]:
                tree["files"] = {}
            request["steps"][0]["image"] = "node:22-bookworm"
            runner.start(request)
            run = runner.run_dir(run_id)
            state = runner.observed_state(run, runner.alive(run))
            self.assertEqual(state["result"], "not_submitted")
            with self.assertRaisesRegex(runner.Refused, "already has a submission record"):
                runner.start(request)
            self.assertEqual(runner.observed_state(run, runner.alive(run)), state)

    def test_passwd_keeps_image_accounts_and_maps_only_a_missing_uid(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "passwd")
            original = b"root:x:0:0:root:/root:/bin/sh\nnode:x:1000:1000:node:/home/node:/bin/sh"
            path.write_bytes(original)
            path.chmod(0o444)
            self.assertFalse(runner.add_passwd_entry(path, 1000, 1000))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
            self.assertTrue(runner.add_passwd_entry(path, 1001, 2001))
            self.assertEqual(path.read_bytes(),
                             original + b"\nsb-run:x:1001:2001:Sandbox run:/sb-run-home:/bin/sh\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_the_slot_is_freed_last_and_the_clean_up_container_is_shut_in(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "layers/1").mkdir(parents=True)
            run, said = object.__new__(runner.Run), []
            run.id, run.dir, run.state = "1223-000000-abcdef", folder, {"notes": []}
            run.serial, run.workers = 1, []
            run.request = {"steps": [{"image": "php:8.3-cli"}]}
            run.guard = threading.Lock()
            run.free_slot = lambda code: said.append(("free", code))

            def docker(*args, **_options):
                said.append(args)
                return subprocess.CompletedProcess(args, 0, "", "")
            with mock.patch.object(runner, "docker", docker), mock.patch.object(runner, "wipe"):
                run.finish("finished", 0, None)
        self.assertEqual([item[0] for item in said], ["ps", "run", "ps", "free"])
        clean = " ".join(said[1])
        for option in ("--network none", "--cap-drop ALL", "--entrypoint sh", "no-new-privileges", "--read-only"):
            self.assertIn(option, clean)
        self.assertEqual(re.findall("--(?:volume|mount|cap-add) (\\S+)", clean),
                         ["DAC_OVERRIDE", "FOWNER", f"{folder}/layers:/layers"])

    def test_only_the_oldest_live_waiter_polls_and_list_refreshes_the_holder(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(runner, "ROOT", folder):
            older, newer = "1227-000001-abcdef", "1227-000002-abcdef"
            for created, name in enumerate([older, newer]):
                path = Path(folder, "runs", name)
                path.mkdir(parents=True)
                runner.write_json(str(path / "state.json"), {"id": name, "created": created, "owner": "test",
                                                        "status": "queued", "waiting_for": ["old"]})
            live = {older, newer}
            with mock.patch.object(runner, "alive", side_effect=lambda path: Path(path).name in live):
                self.assertEqual(runner.oldest_waiter(), older)
                run = runner.Run(newer)
                with mock.patch.object(runner, "lock") as lock, \
                     mock.patch.object(runner.Run, "holders", return_value=["new"]), \
                     mock.patch.object(runner.time, "sleep", side_effect=runner.Stopped):
                    self.assertRaises(runner.Stopped, run.take_slot)
                    lock.assert_not_called()
                    with mock.patch.object(runner, "emit") as emit:
                        runner.show_list({"owner": "test"})
                        self.assertEqual(emit.call_args.kwargs["runs"][0]["waiting_for"], ["new"])
                live.remove(older)
                self.assertEqual(runner.oldest_waiter(), newer)
                run.save(waiting_for=None)
                self.assertIsNone(runner.oldest_waiter())

    def test_the_queue_is_asked_as_often_as_testq_does(self):
        run, naps = object.__new__(runner.Run), []
        run.save = run.holders = lambda **_fields: []

        def lock(path, _flags):
            return None if "slot" in path else os.open(os.devnull, os.O_RDONLY)

        def sleep(seconds):
            naps.append(seconds)
            if len(naps) == 20:
                raise runner.Stopped()
        with mock.patch.object(runner, "lock", lock), mock.patch.object(runner.time, "sleep", sleep):
            self.assertRaises(runner.Stopped, run.take_slot)
        self.assertTrue(all(10 <= nap <= 11 for nap in naps) and len(set(naps)) > 1, naps)

    def test_a_run_that_stops_waiting_gives_its_place_to_the_next(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "locks").mkdir()
            take, handles = runner.lock, []

            def lock(path, flags):
                if "slot" in path:
                    return None
                handles.append(take(path, flags))
                return handles[-1]
            run = object.__new__(runner.Run)
            run.save = run.holders = lambda **_fields: []
            with mock.patch.object(runner, "ROOT", folder), mock.patch.object(runner, "lock", lock), \
                    mock.patch.object(runner.time, "sleep", side_effect=runner.Stopped):
                self.assertRaises(runner.Stopped, run.take_slot)
            self.assertRaises(OSError, os.fstat, handles[0])

    def test_a_run_ends_after_its_workers_and_asks_docker_only_about_a_container(self):
        with tempfile.TemporaryDirectory() as folder:
            run, order = object.__new__(runner.Run), []
            run.id, run.dir, run.serial, run.state = "1223-000000-abcdef", folder, 0, {"notes": []}
            run.request = {"steps": []}
            run.workers = [threading.Thread(target=lambda: (time.sleep(.2), order.append("worker")))]
            run.workers[0].start()
            run.free_slot = lambda _code: order.append("free")
            run.save = lambda **fields: order.append(fields["status"])
            with mock.patch.object(runner, "docker", side_effect=AssertionError("no container was started")):
                run.finish("stopped", 143, None)
        self.assertEqual(order, ["worker", "done", "free"])

    def test_two_files_with_one_name_are_told(self):
        with tempfile.TemporaryDirectory() as folder:
            run = object.__new__(runner.Run)
            run.dir, run.got = folder, set()
            run.request = {"trees": [{"name": "shop"}], "steps": [{}]}
            for path in ("shop/core/out", "core/out"):
                Path(folder, "upper", path).parent.mkdir(parents=True)
                Path(folder, "upper", path).write_text(path)
            upper = os.path.join(folder, "upper")
            self.assertEqual(run.collect(upper, "core/out", "run"), [])
            self.assertEqual(run.collect(upper, "core/out", "run"), [])
            self.assertIn("1 files left out", run.collect(upper, "../core/out", "run")[0])

    def test_one_run_at_a_time_cleans_up(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "locks").mkdir()
            with mock.patch.object(runner, "ROOT", folder), mock.patch.object(runner, "_clean_up") as work:
                held = runner.lock(os.path.join(folder, "locks/clean-up"), runner.fcntl.LOCK_EX)
                runner.clean_up("x")
                work.assert_not_called()
                os.close(held)
                runner.clean_up("x")
                work.assert_called_once_with("x")


@unittest.skipIf(os.getuid() == 0, "sb run refuses a root login on the remote")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.fake = Path(holder.name).resolve()
        for name in ("bin", "server/testq", "containers", "home"):
            (self.fake / name).mkdir(parents=True)
        for name, text in (("ssh", SSH), ("docker", DOCKER), ("composer", COMPOSER), ("upload-proxy", UPLOAD_PROXY)):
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

    def settle(self):
        """Until the processes of all runs have ended, clean-up included."""
        for _ in range(200):
            if not any(runner.alive(str(run)) for run in (self.server / "runs").iterdir()):
                return
            time.sleep(.1)
        self.fail("a run does not end")

    def until(self, path):
        for _ in range(200):
            if path.exists():
                return
            time.sleep(.1)
        self.fail(f"no {path}")

    def begin(self, *args, cwd=None):
        """A run in the background, in the state that its command makes known with a file."""
        return subprocess.Popen([sys.executable, "-c", DRIVER, "run", "--remote", "box", "--json", *args],
                                env=self.env, cwd=cwd or self.project, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)

    def log(self, answer, step="run"):
        return Path(answer["folder"], step + ".log").read_text()

    def test_the_current_files_are_there_and_a_run_changes_nobody_elses(self):
        (self.project / "ignored").write_text("x")
        (self.project / "new;touch evil $(id)").write_text("new\n")
        (self.project / ".env").write_text("x")
        code, answer, said = self.json("--php", "8.3", "--",
                                       "LC_ALL=C ls -A; echo changed > a.txt; cat a.txt; mkdir x; echo y > x/y")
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
        self.assertIn("HOME=/sb-run-home", joined)
        self.assertIn("dst=/sb-run-home", joined)
        self.assertIn("dst=/etc/passwd,readonly", joined)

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

    def test_a_missing_acceptance_reply_reconnects_to_the_same_id(self):
        (self.fake / "upload-mode").write_text("cut")
        code, answer, _ = self.json("--node", "22", "--", 'echo once >> "$FAKE/count"')
        self.assertEqual((code, answer["result"]), (0, "finished"))
        self.assertEqual(self.json("--wait", answer["id"])[0], 0)
        self.assertEqual((self.fake / "count").read_text(), "once\n")

    def test_an_upload_with_a_missing_gzip_trailer_is_never_accepted(self):
        (self.fake / "upload-mode").write_text("truncate")
        code, answer, said = self.json("--node", "22", "--", "true")
        self.assertEqual((code, answer["result"]), (125, "not_submitted"))
        self.assertIn("submission failed before running", answer["notes"][0])
        self.assertNotIn("run accepted", said)
        self.assertFalse((self.fake / "docker.log").exists())
        self.assertEqual(self.json("--wait", answer["id"])[1]["result"], "not_submitted")

    def test_a_source_lock_timeout_identifies_the_pre_submission_phase(self):
        self.json("--node", "22", "--", "true")
        tree = next(path for path in (self.server / "locks").iterdir() if re.fullmatch(r"[0-9a-f]{32}", path.name))
        with tree.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            code, answer, said = self.json("--node", "22", "--max-wait", "3", "--", "true")
        self.assertEqual((code, answer["result"]), (125, "not_submitted"))
        self.assertIn("waiting for the source lock for shop", said)
        self.assertIn("waiting for the source lock for shop", answer["error"])
        self.assertEqual(self.json("--wait", answer["id"])[1]["result"], "not_submitted")

    def test_an_upload_timeout_does_not_try_to_finalize_gzip(self):
        (self.fake / "upload-mode").write_text("block")
        (self.project / "large").write_bytes(os.urandom(2 << 20))
        code, answer, said = self.json("--node", "22", "--max-wait", "3", "--", "true")
        self.assertEqual((code, answer["result"]), (125, "not_submitted"))
        self.assertIn("uploading changed files", answer["error"])
        self.assertNotIn("Traceback", said)
        self.assertFalse((self.fake / "docker.log").exists())

    def test_a_timeout_after_the_final_write_keeps_the_resume_id(self):
        (self.fake / "upload-mode").write_text("stall-reply")
        code, answer, said = self.json("--node", "22", "--max-wait", "3", "--", "true")
        self.assertEqual((code, answer["result"]), (75, "acceptance_unknown"))
        self.assertEqual(answer["wait_cmd"], f"sb run --remote box --wait {answer['id']}")
        self.assertIn("waiting for the remote to confirm acceptance", said)
        self.assertEqual(self.json("--wait", answer["id"])[1]["result"], "not_submitted")

    def test_a_remote_that_does_not_answer_is_an_error_with_its_reason(self):
        (self.fake / "down").touch()
        code, answer, _ = self.json("--php", "8.3", "--", "true")
        self.assertEqual(code, 125)
        self.assertIn("refused", answer["error"])

    def test_max_wait_leaves_it_running_and_stop_ends_only_an_own_run(self):
        code, answer, _ = self.json("--php", "8.3", "--max-wait", "12", "--", "echo here; sleep 50")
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

    def test_stop_reaps_a_cold_image_identity_probe_before_sweeping_containers(self):
        (self.fake / "cold-create").touch()
        process = self.begin("--php", "8.3", "--timeout", "150", "--", "false")
        try:
            self.until(self.fake / "cold-create-pid")
            run = next((self.server / "runs").iterdir())
            code, answer, _ = self.json("--stop", run.name)
            self.assertEqual((code, answer["result"]), (0, "stopped"))
            reported = json.loads(process.communicate(timeout=10)[0])
            self.assertEqual((process.returncode, reported["steps"][0]["exit_code"]), (143, 143))
            self.settle()
            self.assertFalse((self.fake / "swept-while-creating").exists())
            self.assertEqual(list((self.fake / "containers").iterdir()), [])
            self.assertFalse((self.fake / "docker.log").exists())
        finally:
            (self.fake / "cold-create-release").touch()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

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
            return self.begin("--timeout", "20", "--php", "8.3", "--",
                              f"echo {mine} | tee a.txt {mine}.mark; touch $FAKE/{mine}; "
                              f"while [ ! -e $FAKE/{other} ]; do sleep .1; done; cat *.mark a.txt")
        runs = {}
        try:
            runs["first"] = begin("first", "second")
            runs["second"] = begin("second", "first")
            for name, process in runs.items():
                with self.subTest(run=name):
                    answer = json.loads(process.communicate(timeout=60)[0])
                    self.assertEqual(process.returncode, 0, answer.get("error"))
                    self.assertEqual(self.log(answer), f"{name}\n" * 3)
        finally:
            for process in runs.values():
                if process.poll() is None:
                    process.kill()
                process.communicate()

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
        code, answer, said = self.json("--php", "8.3", "--max-wait", "15", "--", "true")
        self.assertEqual(code, 75)
        self.assertIn("slot 1: /x/hub.sh since", said)
        self.assertFalse((self.fake / "docker.log").exists())
        held[1].close()
        self.assertEqual(self.sb("--wait", answer["id"]).returncode, 0)
        self.settle()  # The answer is there before the slot is free: the clean-up comes in between.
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

    def test_explicit_composer_install_reports_a_lock_omitted_by_git(self):
        (self.project / ".gitignore").write_text("composer.lock\n")
        (self.project / "composer.json").write_text("{}")
        (self.project / "composer.lock").write_text('{"packages": []}')
        code, answer, _ = self.json("--php", "8.3", "--install", "--", "true")
        self.assertEqual((code, answer["result"]), (125, "refused"))
        self.assertIn("shop/composer.lock", answer["notes"][0])
        self.assertFalse((self.fake / "docker.log").exists())

        (self.project / "vendor").mkdir()
        (self.project / "vendor/autoload.php").write_text("sent with source\n")
        code, answer, _ = self.json("--php", "8.3", "--install", "--", "cat vendor/autoload.php")
        self.assertEqual((code, self.log(answer)), (0, "sent with source\n"))
        self.assertFalse((self.fake / "composer.log").exists())

    def test_explicit_npm_install_reports_missing_nested_lock_before_running(self):
        (self.project / "app").mkdir()
        (self.project / "app/package.json").write_text("{}")
        code, answer, _ = self.json("--node", "22", "--install", "app", "--", "true")
        self.assertEqual((code, answer["result"]), (125, "refused"))
        self.assertIn("shop/app/package-lock.json", answer["notes"][0])
        self.assertFalse((self.fake / "docker.log").exists())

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


    def test_other_bytes_with_the_same_size_and_time_are_sent(self):
        file = self.project / "a.txt"
        self.json("--php", "8.3", "--", "true")
        info = file.stat()
        file.write_text("two\n")
        os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual((file.stat().st_size, file.stat().st_mtime_ns), (info.st_size, info.st_mtime_ns))
        self.assertEqual(self.log(self.json("--php", "8.3", "--", "cat", "a.txt")[1]), "two\n")

    def test_a_step_ended_by_a_signal_fails_the_run_and_leaves_no_container(self):
        code, answer, _ = self.json("--php", "8.3", "--step", "good=true", "--step",
                                    "bad=echo $$ > $FAKE/pid; kill -9 $PPID; sleep 60")
        self.assertEqual((code, answer["exit_code"]), (137, 137))
        self.assertEqual(list((self.fake / "containers").iterdir()), [])
        self.assertRaises(ProcessLookupError, os.kill, int((self.fake / "pid").read_text()), 0)

    def test_a_failed_write_on_the_server_ends_the_container_before_the_run(self):
        runs = self.server / "runs"
        self.addCleanup(lambda: [run.chmod(0o700) for run in runs.iterdir()])
        code, answer, _ = self.json("--php", "8.3", "--",
                                    f"echo $$ > $FAKE/pid; chmod 500 {runs}/*; echo out; exec sleep 60")
        self.assertEqual((code, answer["ok"]), (125, False))
        self.assertRaises(ProcessLookupError, os.kill, int((self.fake / "pid").read_text()), 0)

    def test_a_dead_runner_loses_its_containers_before_its_record(self):
        process = self.begin("--php", "8.3", "--max-wait", "15", "--", "echo $$ > $FAKE/pid; exec sleep 60")
        self.until(self.fake / "pid")
        run = next((self.server / "runs").iterdir())
        broken = self.fake / "docker-broken"
        broken.write_text(run.name)
        os.kill(json.loads((run / "state.json").read_text())["pid"], signal.SIGKILL)
        self.assertEqual(json.loads(process.communicate(timeout=40)[0])["exit_code"], 125)
        old = time.time() - 4 * 86400
        os.utime(run, (old, old))
        self.json("--php", "8.3", "--", "true")  # Docker does not answer: the record must stay.
        self.settle()
        self.assertTrue((run / "state.json").exists())
        os.kill(int((self.fake / "pid").read_text()), 0)
        broken.unlink()
        os.utime(run, (old, old))
        self.json("--php", "8.3", "--", "true")
        self.settle()
        self.assertRaises(ProcessLookupError, os.kill, int((self.fake / "pid").read_text()), 0)
        self.assertFalse(run.exists())

    def test_it_says_that_docker_does_not_answer(self):
        broken = self.fake / "docker-broken"
        broken.write_text("sb-run")
        done = self.sb("--php", "8.3", "--max-wait", "15", "--", "true")
        self.assertEqual(done.returncode, 75)
        self.assertIn("Docker on the remote does not answer", done.stderr)
        broken.unlink()
        self.settle()

    def test_clean_up_leaves_packages_that_a_run_uses(self):
        (self.project / "composer.lock").write_text('{"packages": []}')
        (self.project / "composer.json").write_text("{}")
        process = self.begin("--php", "8.3", "--install", "--",
                             "touch $FAKE/uses; until [ -e $FAKE/go ]; do sleep .1; done")
        self.until(self.fake / "uses")
        tree = next((self.server / "trees").iterdir())
        layer = next((tree / "packages").iterdir())
        other = self.fake / "core"
        other.mkdir()
        (other / "x").write_text("x")

        def clean_up_much_later():
            old = time.time() - 4 * 86400
            for path in (layer, tree / ".sandbox-run"):
                os.utime(path, (old, old))
            self.json("--php", "8.3", "--", "sleep 1", cwd=other)
        clean_up_much_later()
        self.assertTrue((layer / "files/shop/vendor/autoload.php").exists())
        (self.fake / "go").touch()
        self.assertEqual(json.loads(process.communicate(timeout=40)[0])["exit_code"], 0)
        self.settle()
        clean_up_much_later()
        self.settle()
        self.assertFalse(tree.exists())

    def test_install_does_not_follow_a_link_out_of_the_folder(self):
        outside = self.fake / "outside"
        outside.mkdir()
        (outside / "composer.lock").write_text('{"packages": []}')
        (self.project / "app").symlink_to(outside)
        code, answer, _ = self.json("--php", "8.3", "--install", "app", "--", "true")
        self.assertEqual((code, answer["result"]), (125, "refused"))
        self.assertFalse((self.fake / "composer.log").exists())

    def test_get_of_a_link_brings_nothing(self):
        (self.fake / "outside").mkdir()
        (self.fake / "outside/key").write_text("key")
        code, answer, _ = self.json("--php", "8.3", "--get", "out", "--get", "in", "--",
                                    "ln -s $FAKE/outside out; mkdir in; ln -s $FAKE/outside/key in/key; echo a > in/a")
        self.assertEqual((code, [Path(path).name for path in answer["files"]]), (0, ["a"]))

    def test_files_with_names_like_a_temporary_one_all_come_back(self):
        _, answer, _ = self.json("--php", "8.3", "--get", "out", "--",
                                 "mkdir out; echo whole > out/report; echo part > out/report.partial")
        self.assertEqual({Path(path).name: Path(path).read_text() for path in answer["files"]},
                         {"report": "whole\n", "report.partial": "part\n"})

    def test_logs_on_the_server_are_for_their_owner_only(self):
        self.server.mkdir()
        (self.server / ".sandbox-run").touch()
        self.server.chmod(0o755)
        self.json("--php", "8.3", "--", "true")
        for folder in (self.server, self.server / "runs", next((self.server / "runs").iterdir())):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700, folder)

    def test_max_wait_holds_while_the_connection_opens(self):
        (self.fake / "slow").touch()
        began = time.monotonic()
        code, answer, _ = self.json("--php", "8.3", "--max-wait", "2", "--", "true")
        self.assertEqual(code, 125)
        self.assertIn("nothing ran", answer["error"])
        self.assertLess(time.monotonic() - began, 12)


class Registration(unittest.TestCase):
    def test_the_guide_and_help_warn_that_made_files_are_not_kept(self):
        def text(*argv):
            done = run_test_process([str(ROOT / "sb"), *argv], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            return " ".join(done.stdout.split())
        self.assertIn("Files the run makes are not kept: name them with --get PATH", text("guide", "--search", "run"))
        self.assertIn("next job in the same workspace does not keep the files", text("guide", "--search", "job"))
        self.assertIn("other files it makes are not kept", text("run", "--help"))

    def test_the_guide_names_it_first_for_tests(self):
        done = run_test_process([str(ROOT / "sb"), "guide", "--search", "test"], cwd=ROOT,
                                capture_output=True, text=True)
        self.assertRegex(done.stdout.splitlines()[1], r"(sb|sandbox) run --remote", done.stderr)


if __name__ == "__main__":
    unittest.main()
