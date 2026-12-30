"""What everyday commands no longer do: parse one file twice, ask for the remote
home first, load every command for a job read, or wait in the job queue for a file read."""

import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from sandbox import yaml_text
from sandbox.commands import manifest
from sandbox.core import _config
from sandbox.core import _remote as sr
from sandbox.readiness import check
from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError
from tests.subprocess_support import run_test_process, synthetic_environment

REPO = Path(__file__).resolve().parent.parent
REMOTE = {"ssh": "ubuntu@203.0.113.7", "provisioned": True}
JOB = "c" * 32
WORD = '"${SANDBOX_HOME:-$HOME/sandbox}/sb-src/sb"'
LOOKUP = "echo ${SANDBOX_HOME:-$HOME/sandbox}"


def _answer(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class YamlTextTests(unittest.TestCase):
    def test_equal_text_is_parsed_once_and_changed_text_again(self):
        with mock.patch.object(yaml_text, "_parsed", type(yaml_text._parsed)()), \
                mock.patch.object(yaml, "safe_load", wraps=yaml.safe_load) as parse:
            self.assertEqual(yaml_text.safe_load("a: [1]\n"), {"a": [1]})
            self.assertEqual(yaml_text.safe_load("a: [1]\n"), {"a": [1]})
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(yaml_text.safe_load("a: [2]\n"), {"a": [2]})
            self.assertEqual(parse.call_count, 2)

    def test_a_caller_that_changes_its_value_changes_no_other(self):
        first = yaml_text.safe_load("a: {b: [1]}\n")
        first["a"]["b"].append(2)
        self.assertEqual(yaml_text.safe_load("a: {b: [1]}\n"), {"a": {"b": [1]}})

    def test_errors_are_raised_every_time(self):
        for _ in range(2):
            with self.assertRaises(yaml.YAMLError) as caught:
                yaml_text.safe_load("a: [1\nb: 2\n")
            self.assertIsNotNone(caught.exception.problem_mark)

    def test_the_memo_is_bounded(self):
        for number in range(yaml_text._KEEP * 2):
            yaml_text.safe_load(f"n: {number}\n")
        self.assertLessEqual(len(yaml_text._parsed), yaml_text._KEEP)

    def test_an_edited_config_file_is_seen_by_the_next_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sandbox.local.yml"
            path.write_text("a: 1\n")
            self.assertEqual(_config._load_yaml_mapping(path), {"a": 1})
            path.write_text("a: 2\n")
            self.assertEqual(_config._load_yaml_mapping(path), {"a": 2})


class OneTripReadTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.answers = {}
        patcher = mock.patch.object(sr, "ssh_run", self.ssh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ssh(self, _remote, command, timeout=30, **_):
        self.calls.append((command, timeout))
        for prefix, script in self.answers.items():
            if command.startswith(prefix):
                return script.pop(0) if len(script) > 1 else script[0]
        raise AssertionError(command)

    def transport(self):
        return RemoteJobTransport(deploy=None, ssh_run=sr.ssh_run, remote_lookup=lambda _n: dict(REMOTE),
                                  remote_sb_path=sr.remote_sb_path)

    def test_a_job_read_is_one_command(self):
        page = {"ok": True, "job_id": JOB, "stream": "combined", "data": ""}
        self.answers = {WORD: [_answer(json.dumps(page) + "\n")]}
        self.transport().status("r", JOB)
        self.transport().read_output("r", JOB)
        commands = [command for command, _timeout in self.calls]
        self.assertEqual(commands[0], f"{WORD} job-status {JOB} --json")
        self.assertTrue(commands[1].startswith(f"{WORD} job-output {JOB} "))
        self.assertEqual(len(commands), 2)
        # The lookup's 15 seconds and the command's 25 now cover the one trip.
        self.assertEqual({timeout for _command, timeout in self.calls}, {40})

    def test_a_resolved_home_is_used_as_before(self):
        self.answers = {LOOKUP: [_answer("/srv/sandbox\n")],
                        "/srv/sandbox/sb-src/sb": [_answer(json.dumps({"ok": True}) + "\n")]}
        with sr.remote_home_cache():
            sr.resolve_sandbox_home(dict(REMOTE))
            self.transport().control("r", ["job-list"])
        self.assertEqual(self.calls[1], ("/srv/sandbox/sb-src/sb job-list --json", 25))

    def test_a_command_that_changes_something_still_looks_the_home_up_first(self):
        self.answers = {LOOKUP: [_answer("/srv/sandbox\n")],
                        "/srv/sandbox/sb-src/sb": [_answer(json.dumps({"ok": True}) + "\n")]}
        self.transport().control("r", ["job-cancel", JOB])
        self.assertEqual([command for command, _timeout in self.calls],
                         [LOOKUP, f"/srv/sandbox/sb-src/sb job-cancel {JOB} --json"])

    def test_a_lost_connection_falls_back_to_the_lookup_and_its_retries(self):
        lost = _answer(returncode=255, stderr="kex_exchange_identification: Connection reset by peer\n")
        self.answers = {WORD: [lost], LOOKUP: [lost, _answer("/srv/sandbox\n")],
                        "/srv/sandbox/sb-src/sb": [_answer(json.dumps({"ok": True}) + "\n")]}
        with mock.patch.object(sr.time, "sleep"):
            self.assertEqual(self.transport().control("r", ["job-status", JOB]), {"ok": True})
        self.assertEqual(len(self.calls), 4)

    def test_a_refusal_by_the_remote_command_is_not_sent_again(self):
        self.answers = {WORD: [_answer(json.dumps({"ok": False, "error": "no such job"}) + "\n", 1)]}
        with self.assertRaises(RemoteJobTransportError):
            self.transport().control("r", ["job-status", JOB])
        self.assertEqual(len(self.calls), 1)

    def test_the_word_reaches_the_same_cli_as_the_lookup(self):
        """Run by a real shell: a custom home, one with a space, and the default."""
        with tempfile.TemporaryDirectory() as folder:
            for name in ("sandbox", "other home"):
                cli = Path(folder) / name / "sb-src" / "sb"
                cli.parent.mkdir(parents=True)
                cli.write_text(f'#!/bin/sh\necho "{name} $*"\n')
                cli.chmod(0o755)
            for extra, name in (({}, "sandbox"), ({"SANDBOX_HOME": f"{folder}/other home"}, "other home")):
                environment = synthetic_environment({"HOME": folder, **extra})
                result = run_test_process(["sh", "-c", f"{WORD} job-list --json"], env=environment,
                                          capture_output=True, text=True)
                self.assertEqual(result.stdout, f"{name} job-list --json\n", result.stderr)


class ReadinessHomeTests(unittest.TestCase):
    def test_probe_threads_use_the_home_the_command_resolved(self):
        lookups = []

        def ssh(_remote, command, timeout=30, **_):
            lookups.append((command, threading.current_thread().name))
            return _answer("/srv/sandbox\n")

        seen = {}
        probes = SimpleNamespace(sb_path=sr.remote_sb_path, ssh_run=ssh, service_status=None,
                                 capacity_decision=None, propose=None, job_check=None)

        def ownership(_ssh, _registration, _name, sb_path, instance=None):
            seen["sb_path"] = sb_path
            return {"aspect": "ownership_repair", "state": "ready"}

        ready = lambda aspect: (lambda *_a, **_k: {"aspect": aspect, "state": "ready"})  # noqa: E731
        with mock.patch.object(sr, "ssh_run", ssh), \
                mock.patch.object(check.rows, "reachability", ready("reachability")), \
                mock.patch.object(check.rows, "capacity", ready("capacity")), \
                mock.patch.object(check.rows, "runtime_compatibility",
                                  lambda *_a: ({"aspect": "runtime_compatibility", "state": "ready"}, None)), \
                mock.patch.object(check.rows, "ownership_repair", ownership), \
                sr.remote_home_cache():
            sr.resolve_sandbox_home(dict(REMOTE))
            check._evaluate(dict(REMOTE), "r", probes)
        self.assertEqual(seen["sb_path"], "/srv/sandbox/sb-src/sb")
        self.assertEqual(len(lookups), 1)


class PartlyLoadedCliTests(unittest.TestCase):
    """A job read loads one command module; everything it prints stays the same."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)

    def sb(self, *argv, trace=False):
        python = [sys.executable, *(["-X", "importtime"] if trace else [])]
        return run_test_process([*python, str(REPO / "sb"), *argv], cwd=self.home, capture_output=True, text=True,
                                env=synthetic_environment({"HOME": self.home, "SANDBOX_HOME": f"{self.home}/sandbox",
                                                           "SANDBOX_AUTO_UPDATE": "0"}))

    def test_only_an_exact_first_word_selects_less(self):
        everything = manifest.BUILTIN_COMMAND_MODULES
        self.assertEqual(manifest.sufficient_modules(["job-status", JOB]), ("sandbox.commands.jobs_runtime",))
        for argv in ([], ["job-start"], ["job-stat", JOB], ["--strict-runtime", "job-status"],
                     ["host", "logs"], ["job-capabilities"], ["guide"]):
            self.assertEqual(manifest.sufficient_modules(argv), everything, argv)

    def test_only_feedback_reads_use_the_smaller_catalog(self):
        for action in ("counts", "list"):
            args = ["feedback", action]
            self.assertEqual(manifest.sufficient_modules(args + ["--json"]), ("sandbox.commands.feedback",))
            for flag in ("-h", "--help", "--help-all"):
                self.assertEqual(manifest.sufficient_modules(args + [flag]), manifest.BUILTIN_COMMAND_MODULES)
            response = self.sb(*args, "--json", trace=True)
            self.assertEqual(response.returncode, 0, response.stderr[-1000:])
            self.assertTrue(json.loads(response.stdout)["ok"])
            self.assertNotIn("| sandbox.core._hosting", " ".join(response.stderr.split()))
        for argv in (["feedback"], ["feedback", "submit"], ["feedback", "review"]):
            self.assertEqual(manifest.sufficient_modules(argv), manifest.BUILTIN_COMMAND_MODULES)
        error = self.sb("feedback", "list", "--no-such-option")
        self.assertEqual(error.returncode, 2)
        self.assertIn("publisher-proof", error.stderr)
        for args in (["counts"], ["list", "--limit", "invalid"], ["list", "--since", "invalid"]):
            argv = ["feedback", *args, "--json"]
            actual = self.sb(*argv)
            full = run_test_process(
                [sys.executable, "-X", "sandbox_all_commands", str(REPO / "sb"), *argv],
                cwd=self.home, capture_output=True, text=True,
                env={"HOME": self.home, "SANDBOX_HOME": f"{self.home}/sandbox", "SANDBOX_AUTO_UPDATE": "0"},
            )
            self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                             (full.returncode, full.stdout, full.stderr), args)

    def test_the_hosted_status_reads_load_one_module(self):
        for words in (["host", "stack", "list"], ["host", "follow", "status"], ["host", "follow", "status-direct"]):
            self.assertEqual(manifest.sufficient_modules([*words, "--json"]), ("sandbox.commands.hosting",))
        for words in (["host", "stack", "up"], ["host", "follow", "remove"], ["host", "stack"], ["host", "list"]):
            self.assertEqual(manifest.sufficient_modules(words), manifest.BUILTIN_COMMAND_MODULES)
        result = self.sb("host", "stack", "list", "--remote", "nowhere", "--json", trace=True)
        self.assertEqual(json.loads(result.stdout)["ok"], False, result.stderr[-2000:])
        self.assertNotIn("| sandbox.recovery.context", " ".join(result.stderr.split()))
        usage = self.sb("host", "stack", "list", "--no-such-option")
        self.assertIn("publisher-proof", usage.stderr)

    def test_every_job_read_is_owned_by_the_module_it_loads(self):
        from sandbox.registry import COMMAND_SPECS
        manifest.load_builtin_commands()
        for name in manifest.JOB_READ_COMMANDS:
            self.assertEqual(COMMAND_SPECS.get(name).owner, "sandbox.commands.jobs_runtime")

    def test_a_job_read_leaves_the_other_commands_and_compose_alone(self):
        result = self.sb("job-status", JOB, "--local", "--json", trace=True)
        self.assertEqual(result.returncode, 1, result.stderr[-2000:])
        self.assertIn('"ok": false', result.stdout)
        # importtime does not name a module loaded by import_module, only what it imports.
        self.assertNotIn("| sandbox.core._hosting", " ".join(result.stderr.split()))
        every = self.sb("job-capabilities", "--json", trace=True)
        self.assertIn("| sandbox.core._hosting", " ".join(every.stderr.split()))
        self.assertFalse((Path(self.home) / "sandbox" / "runtime" / "compose").exists())

    def test_help_and_errors_still_name_every_command(self):
        wrong = self.sb("job-status", JOB, "--no-such-option")
        self.assertEqual(wrong.returncode, 2)
        self.assertIn("publisher-proof", wrong.stderr)
        self.assertIn("unrecognized arguments: --no-such-option", wrong.stderr)
        self.assertEqual(wrong.stderr.count("unrecognized arguments"), 1)
        usage = self.sb("job-status", "--help")
        self.assertEqual((usage.returncode, usage.stderr), (0, ""))
        self.assertIn("usage: sandbox job-status", usage.stdout)

    def test_the_core_package_alone_loads_no_http_client(self):
        code = "import sys, sandbox.core; print('sandbox.services' in sys.modules, 'urllib.request' in sys.modules)"
        result = run_test_process([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                                  env=synthetic_environment({"HOME": self.home}))
        self.assertEqual(result.stdout, "False False\n", result.stderr[-2000:])

    def test_importing_the_cli_elsewhere_loads_every_command(self):
        code = ("import sys; sys.argv = ['sb', 'job-status', 'x']; from sandbox.cli import COMMANDS; "
                "print('host' in COMMANDS, 'job-status' in COMMANDS)")
        result = run_test_process([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                                  env=synthetic_environment({"HOME": self.home}))
        self.assertEqual(result.stdout.strip(), "True True", result.stderr)


if __name__ == "__main__":
    unittest.main()
