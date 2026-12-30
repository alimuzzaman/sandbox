"""The digest beside a finished job's log: quoted lines, never a verdict or a count of ours.

The log shapes are the ones retained jobs really printed, with made-up names.
"""

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sandbox.application.job_service import JobService
from sandbox.application.job_wait import JobObserver, status_wait_text
from sandbox.commands.jobs_runtime import cmd_job_status
from sandbox.jobs import digest, supervisor
from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.scheduler import JobScheduler
from sandbox.jobs.storage import JobStorage
from sandbox.services.redaction import REDACTED

ROOT = Path(__file__).resolve().parents[1]


def make(stdout, stderr="", *, failed=True, read=True, **kwargs):
    out, err = stdout.encode(), stderr.encode()
    return digest.make([(out, len(out) + (not read)), (err, len(err))], failed=failed, **kwargs).splitlines()


def quoted(*args, **kwargs):
    """The digest without the end of the log, which has tests of its own."""
    lines = make(*args, **kwargs)
    return lines[:lines.index(END)] if END in lines else lines


PHPUNIT = """There was 1 error:

1) Acme\\Tests\\CacheTest::test_purge
Error: Call to undefined function wp_x()

--

There was 1 failure:

1) Acme\\Tests\\CacheTest::test_store with data set "empty" ('')
Failed asserting that false is true.

--

There were 2 skipped tests:

1) Acme\\Tests\\RedisTest::test_lzf
2) Acme\\Tests\\RedisTest::test_zstd

ERRORS!
Tests: 40, Assertions: 90, Errors: 1, Failures: 1, Skipped: 2.
"""
VITEST = """\x1b[31m FAIL \x1b[39m src/a.test.ts > group > one
 FAIL  src/b.test.ts > group > one
AssertionError: expected 1 to be 2
[2m Test Files [22m [1m[31m2 failed[39m[22m[2m | [22m[1m[32m3 passed[39m[22m (5)
      Tests  2 failed | 30 passed (32)
"""
UNITTEST = """======================================================================
FAIL: test_total (tests.test_x.Case.test_total) (n=2)
Sums: all of them
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/w/tests/test_x.py", line 9, in test_total
    self.assertEqual(a, b)
AssertionError: 1 != 2 : totals

----------------------------------------------------------------------
Ran 12 tests in 3.210s

FAILED (failures=1)
"""
NODE = """    not ok 1 - reads a number
      ---
      error: |-
        Expected values to be strictly equal:

        256 !== 1500
      ...
not ok 2 - later # TODO write it
# tests 3
# pass 1
# fail 1
"""
PLAYWRIGHT = """  1) [chromium] › e2e/a.spec.ts:4:3 › page › loads ─────────

    Error: expect(locator).toBeVisible() failed

  2) [chromium] › e2e/b.spec.ts:4:3 › page › blinks ────────

    Error: blinked

  1 failed
    [chromium] › e2e/a.spec.ts:4:3 › page › loads ─────────
  1 flaky
    [chromium] › e2e/b.spec.ts:4:3 › page › blinks ────────
  11 passed (12.2m)
"""
NAMES, LAST, ERRORS, END = ("failed tests named in the log:", "last test summary lines in the log:",
                            "last error lines in the log:", "last lines of the log:")


class QuoteTests(unittest.TestCase):
    def test_each_runner(self):
        for text, expected in (
                (PHPUNIT, [NAMES, "  Acme\\Tests\\CacheTest::test_purge", "    Error: Call to undefined function wp_x()",
                           "  Acme\\Tests\\CacheTest::test_store with data set \"empty\" ('')",
                           "    Failed asserting that false is true.",
                           LAST, "Tests: 40, Assertions: 90, Errors: 1, Failures: 1, Skipped: 2."]),
                (" ✔ Keeps it\n ✘ Drops it\n   │\n   │ Failed asserting that 1 is 2.\n",
                 [NAMES, "  Drops it", "    Failed asserting that 1 is 2."]),
                (VITEST, [NAMES, "  src/a.test.ts > group > one", "  src/b.test.ts > group > one",
                          "    AssertionError: expected 1 to be 2",
                          LAST, " Test Files  2 failed | 3 passed (5)", "      Tests  2 failed | 30 passed (32)"]),
                (UNITTEST, [NAMES, "  test_total (tests.test_x.Case.test_total) (n=2)",
                            "    AssertionError: 1 != 2 : totals", LAST, "Ran 12 tests in 3.210s", "FAILED (failures=1)"]),
                (NODE, [NAMES, "  reads a number", "    Expected values to be strictly equal:",
                        LAST, "# tests 3", "# pass 1", "# fail 1"]),
                (PLAYWRIGHT, [NAMES, "  [chromium] › e2e/a.spec.ts:4:3 › page › loads",
                              "    Error: expect(locator).toBeVisible() failed",
                              LAST, "  1 failed", "  1 flaky", "  11 passed (12.2m)"])):
            with self.subTest(expected[1]):
                self.assertEqual(quoted(text), expected)

    def test_a_passing_job_gets_only_the_summary_lines(self):
        self.assertEqual(make(PHPUNIT + "Error: x: y\n", failed=False),
                         [LAST, "Tests: 40, Assertions: 90, Errors: 1, Failures: 1, Skipped: 2."])
        self.assertEqual(make("deployed\n", failed=False), [])

    def test_two_runners_in_one_log_with_the_first_failing(self):
        for text in (NODE + "progress\n" * 500 + "# tests 3\n# pass 3\n# fail 0\n",
                     NODE + "OK (4 tests, 9 assertions)\n"):
            lines = quoted(text)
            self.assertEqual(lines[1], "  reads a number")
            self.assertIn("# fail 1", lines)
            self.assertIn(text.splitlines()[-1], lines)

    def test_a_cut_last_line_is_not_quoted_as_a_number_or_a_name(self):
        self.assertEqual(quoted("# tests 40\n# fail 1"), [LAST, "# tests 40"])  # It was "# fail 12".
        self.assertEqual(make("not ok 4 - half a na"), [])
        for error, last in (("timed out after 9s", []), (None, ["# fail 1"])):
            # Only a cell that was stopped can end inside a number; every cell lacks its last newline.
            cell = json.dumps({"ok": False, "cells": [{"output": "# tests 40\n# fail 1", "error": error}]})
            self.assertEqual(quoted(cell + "\n")[:3][1:2 + len(last)], ["# tests 40", *last])
            self.assertEqual("# fail 1" in quoted(cell + "\n"), bool(last))
        cell = json.dumps({"ok": True, "cells": [{"output": "x\nOK (4 tests, 9 assertions)", "error": None}]})
        self.assertEqual(make(cell + "\n", failed=False), [LAST, "OK (4 tests, 9 assertions)"])

    def test_errors_without_a_test(self):
        self.assertEqual(quoted('{"ok": false, "code": "stack_not_found", "error": "no stack pr-1"}\nnoise\n'),
                         [ERRORS, "  error: stack_not_found: no stack pr-1"])
        self.assertEqual(make("a.ts(3,1): error TS2322: no\n", "fatal: gone"),
                         [ERRORS, "  a.ts(3,1): error TS2322: no", "  fatal: gone"])

    def test_a_ci_result_is_decoded(self):
        log = "\n".join(["[CI/unit] Start image", "[CI/unit]   | not ok 4 - keeps “both” 🚀", "[CI/unit]   |   ---",
                         "[CI/unit]   |   error: 'timed out'", "[CI/unit]   | # tests 9", "[CI/unit]   | # fail 1",
                         "[CI/unit]   ❌  Failure - Main tests [9m56.1s]"])
        cell = {"output": log, "error": None}
        expected = [NAMES, "  keeps “both” 🚀", "    'timed out'", LAST, "# tests 9", "# fail 1",
                    ERRORS, "  ❌  Failure - Main tests [9m56.1s]"]
        self.assertEqual(quoted(json.dumps({"ok": False, "cells": [cell]}) + "\n"), expected)
        self.assertEqual(quoted(json.dumps({"ok": False, "cells": [{**cell, "output_cut": True}]}) + "\n"),
                         [digest.CUT, *expected])

    def test_a_failed_job_always_shows_the_end_of_its_log(self):
        passed = "OK (4 tests, 9 assertions)\n"
        self.assertEqual(make(passed, "make: *** [package] Error 2\n"),
                         [LAST, passed.strip(), END, "  make: *** [package] Error 2"])
        self.assertEqual(make(passed + "".join(f"step {n}\n" for n in range(9))),
                         [LAST, passed.strip(), END, *(f"  step {n}" for n in range(4, 9))])
        self.assertEqual(make("a\nb\n" + passed + "fatal: gone\n"),
                         [LAST, passed.strip(), ERRORS, "  fatal: gone", END, "  a", "  b"])
        self.assertEqual(make(passed + "make: *** Error 2\n", failed=False), [LAST, passed.strip()])
        self.assertEqual(make("nothing known\n"), [])  # The status keeps the longer raw end of today.
        # The order in which both streams were written wins over one stream after the other.
        self.assertEqual(make(passed + "last\n", "first\n", newest=b"first\nlast\n")[-2:], ["  first", "  last"])

    def test_it_says_when_only_the_end_was_read(self):
        for kwargs in ({"read": False}, {"whole": False}):
            self.assertEqual(quoted("cut\n# fail 1\n", **kwargs), [digest.CUT, LAST, "# fail 1"])
        self.assertEqual(quoted("# fail 1\n" + "x\n" * digest.STREAM_LINES + "# fail 2\n"), [digest.CUT, LAST, "# fail 2"])

    def test_broken_output_never_raises(self):
        for text in ("\x00" * 50, "\ufffd\n", '{"ok": false, "code": ' + "9" * 5000 + "}\n",
                     '{"ok": false, "a": ' + "[" * 5000 + "\n", '{"ok": false, "error": {"a": [1]}}\n',
                     "FAIL: \n FAIL  \n1) \nnot ok 1 - \n  1 failed\n", "[/] | " * 99, "\r\r\n\r" * 99):
            make(text)


class SizeTests(unittest.TestCase):
    HEADERS = {"phpunit": "There were 9 failures:\n" + "1) A\\B::test_{0}\nno {0}\n",
               "testdox": " ✘ Drops {0}\n", "vitest": " FAIL  a.test.ts > {0}\n", "tap": "not ok {0} - t {0}\n",
               "unittest": "ERROR: test_{0} (t.C.test_{0})\n", "spec": "✖ t {0} (1.2ms)\n",
               "playwright": "  1) [c] › a.spec.ts:1:1 › t {0} ───\n", "json": '{{"ok": false, "code": "c", "error": "{0}"}}\n'}

    def test_at_most_4_kb_with_any_log(self):
        for text in (*self.HEADERS.values(), "Error: ✘ " + "é" * 300 + " {0}\n", "# fail {0}\n", "OK, but " + "›" * 900 + "\n"):
            lines = make("".join(text.format(n) for n in range(9000)))
            self.assertLess(len(json.dumps("\n".join(lines))), digest.FILE_BYTES)
            self.assertGreater(len(lines), 1)

    def test_1_mb_takes_under_a_second(self):
        samples = {**self.HEADERS, "logs": PHPUNIT.replace("{", "(") + VITEST + UNITTEST + NODE + PLAYWRIGHT,
                   "short": "a\n", "blank": "\n", "one line": "FAIL › error TS1 (", "spaces": " " * 999 + "\n"}
        for name, text in samples.items():
            unit = "".join(text.format(n) for n in range(50))
            raw = (unit * (1_048_576 // len(unit.encode()) + 1)).encode()[:1_048_576]
            with self.subTest(name):
                started = time.process_time()
                digest.make([(raw, len(raw))], failed=True, newest=raw[-digest.LAST_BYTES:])
                self.assertLess(time.process_time() - started, 1.0)


class SecretTests(unittest.TestCase):
    SECRET = 'p"w\\d/é-zeta-9'

    def test_a_secret_in_any_form_is_hidden(self):
        cell = json.dumps({"ok": False, "cells": [{"output": f"a\nError: x: {self.SECRET}\nb"}]})
        for text, read, value in (
                (cell + "\n", True, self.SECRET), (cell + "\n", True, self.SECRET.encode()),
                (f"Error: x: {json.dumps(self.SECRET)}\n", True, self.SECRET),
                ("Error: x: plain-\x1b[31msecret\x1b[0m-value\n", True, "plain-secret-value"),
                ("Error: x: plain-[31msecret[0m-value\n", True, "plain-secret-value"),
                ("t\nError: x: second-secret-line\n", False, "first-secret-line\nsecond-secret-line")):
            with self.subTest(text):
                lines = "\n".join(make(text, read=read, secrets=(value,)))
                self.assertIn("[REDACTED]", lines)
                for part in ("zeta", "secret"):
                    self.assertNotIn(part, lines)
        lines = make("Error: Authorization: Bear\x1b[31mer abcdefghijklmnopqrstuvwxyz0123456789\n")
        self.assertNotIn("abcdefghijklmnop", "\n".join(lines))

    def test_the_text_is_redacted_again_before_it_is_written(self):
        with patch.object(digest, "redact_text", side_effect=lambda text, **_: text.replace("two", "[REDACTED]")
                          if text.startswith(ERRORS) else text):
            self.assertEqual(make("Error: x: two\n"), [ERRORS, "  Error: x: [REDACTED]"])


class JobTests(unittest.TestCase):
    """Real supervised jobs, read the way a status reads them."""

    PRINT = "printf 'not ok 1 - one\\n  error: no\\n# fail 1\\n'; "
    TEXT = f"{NAMES}\n  one\n    no\n{LAST}\n# fail 1\n{END}\n  not ok 1 - one\n  error: no"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repository = JobRepository(Path(self.temp.name) / "registry.sqlite")
        self.addCleanup(self.repository.close)
        self.storage = JobStorage(self.temp.name, free_disk_reserve=0)
        self.descriptors = []
        self.service = JobService(self.repository, self.storage, None, launcher=self.descriptors.append)

    def submission(self, script, label="default", **kwargs):
        return JobSubmission("test", self.temp.name, "p", "local", label, ("/bin/sh", "-c", script),
                             kwargs.pop("seconds", 20), SourceIdentity("source"), **kwargs)

    def run_job(self, script, **kwargs):
        job = self.service.submit(self.submission(script, **kwargs))["job_id"]
        supervisor.main([str(self.descriptors[-1])])
        return job

    def file(self, job):
        return self.storage.job_dir(job) / "output" / digest.FILE

    def state(self, job):
        return digest.attach(self.service.get(job), self.service)

    def test_a_failed_job_has_a_private_file_and_nothing_in_the_database(self):
        job = self.run_job(self.PRINT + "exit 3")
        state = self.state(job)
        self.assertEqual((state["lifecycle"], state["exit_code"], state[digest.FIELD]), ("failed", 3, self.TEXT))
        self.assertEqual(stat.S_IMODE(self.file(job).stat().st_mode), 0o600)
        self.assertEqual(sorted(path.name for path in self.file(job).parent.iterdir()),
                         ["combined.jsonl", digest.FILE, "stdout"])
        self.assertNotIn("not ok", json.dumps(self.repository.snapshot(job)["result_json"]))
        self.assertEqual(digest.status_text(state), "exit code 3\n" + self.TEXT)

    def test_it_goes_with_the_log(self):
        job = self.run_job(self.PRINT + "exit 3")
        self.service.cleanup(job)
        self.assertFalse(self.file(job).exists())
        self.assertNotIn(digest.FIELD, self.state(job))

    def test_the_end_of_both_streams_in_the_order_they_were_written(self):
        job = self.run_job("echo one >&2; sleep .1; echo 'OK (1 test, 1 assertion)'; sleep .1; "
                           "echo 'make: *** Error 2' >&2; sleep .1; echo two; exit 2")
        self.assertEqual(self.state(job)[digest.FIELD].splitlines(), [
            LAST, "OK (1 test, 1 assertion)", END, "  one", "  make: *** Error 2", "  two"])

    def test_a_passing_job(self):
        self.assertEqual(self.state(self.run_job(self.PRINT))[digest.FIELD], f"{LAST}\n# fail 1")
        self.assertFalse(self.file(self.run_job("echo deployed")).exists())

    def test_the_job_has_ended_and_its_slot_is_free_before_the_digest(self):
        job = self.service.submit(self.submission(self.PRINT + "exit 3"))["job_id"]
        JobScheduler(self.repository, min_free_disk_mb=0, min_free_memory_mb=0).acquire(self.repository.get(job))

        def look(_path=None):
            return self.repository.get(job)["lifecycle"], self.repository.connection.execute(
                "SELECT COUNT(*) FROM host_capacity_leases WHERE job_id=?", (job,)).fetchone()[0]
        self.assertEqual(look()[1], 1)
        seen = []
        with patch.object(digest, "run", side_effect=lambda path: seen.append(look())):
            supervisor.main([str(self.descriptors[-1])])
        self.assertEqual(seen, [("failed", 0)])

    def test_a_kill_between_the_end_and_the_digest_loses_only_the_digest(self):
        job = self.service.submit(self.submission("exit 0"))["job_id"]
        program = ("import os, signal, sys\nfrom sandbox.jobs import digest, supervisor\n"
                   "digest.run = lambda path: os.kill(os.getpid(), signal.SIGKILL)\nsupervisor.main(sys.argv[1:])\n")
        ended = subprocess.run([sys.executable, "-c", program, str(self.descriptors[-1])], cwd=ROOT, timeout=30)
        self.assertEqual(ended.returncode, -signal.SIGKILL)
        state = self.state(job)
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("succeeded", 0))
        self.assertNotIn(digest.FIELD, state)

    def ended(self):
        """A job that failed and has no digest yet."""
        job = self.service.submit(self.submission(self.PRINT + "exit 3"))["job_id"]
        supervisor.run_descriptor(self.descriptors[-1])
        return job

    def names(self, job):
        return sorted(path.name for path in self.file(job).parent.iterdir())

    def test_a_full_disk_leaves_the_result_and_no_part_of_a_file(self):
        for target in ("fsync", "rename"):
            with self.subTest(target):
                job = self.ended()
                with patch.object(digest.os, target, side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                        self.assertRaises(OSError):
                    digest.write(self.descriptors[-1])
                self.assertEqual(self.repository.get(job)["exit_code"], 3)
                self.assertEqual(self.names(job), ["combined.jsonl", "stdout"])

    def test_nothing_comes_back_after_a_clean_up(self):
        for point in ("make", "_publish"):
            with self.subTest(point):
                job, real = self.ended(), getattr(digest, point)

                def cleaned(*args, **kwargs):
                    self.service.cleanup(job)
                    return real(*args, **kwargs)
                with patch.object(digest, point, side_effect=cleaned), self.assertRaises(OSError):
                    digest.write(self.descriptors[-1])
                self.assertFalse(self.file(job).parent.exists())
        with self.assertRaises(OSError):
            digest.write(self.descriptors[-1])
        self.assertFalse(self.file(job).parent.exists())

    def test_a_link_to_another_jobs_log_is_neither_read_nor_written(self):
        other = self.run_job("printf 'fatal: private\\n'; exit 1")
        before = self.file(other).read_bytes()
        job = self.ended()
        for name in ("stdout", ""):
            place = self.file(job).parent / name
            shutil.rmtree(place)
            place.symlink_to(self.file(other).parent / name, target_is_directory=True)
            with self.assertRaises(OSError):
                digest.write(self.descriptors[-1])
            self.assertNotIn(digest.FIELD, self.state(job))
        self.assertEqual(self.file(other).read_bytes(), before)

    def test_a_stuck_digest_does_not_keep_the_supervisor(self):
        self.ended()
        stuck, children, popen = Path(self.temp.name) / "stuck", [], subprocess.Popen
        os.mkfifo(stuck)  # Reading it blocks for ever.

        def start(*args, **kwargs):
            children.append(popen(*args, **kwargs))
            return children[-1]
        with patch.object(digest, "DEADLINE_SECONDS", 1), patch.object(digest.subprocess, "Popen", side_effect=start), \
                patch.object(supervisor, "run_descriptor", return_value=7):
            started = time.monotonic()
            self.assertEqual(supervisor.main([str(stuck)]), 7)
            self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(children[0].wait(5), -signal.SIGKILL)

    def test_a_child_that_cannot_start_or_be_ended_does_not_matter(self):
        child = Mock(**{"wait.side_effect": subprocess.TimeoutExpired("digest", 5)})
        for change in ({"side_effect": OSError("no memory")}, {"return_value": child}):
            with patch.object(digest.subprocess, "Popen", **change):
                digest.run("descriptor.json")
        child.kill.assert_called_once_with()

    def test_a_timed_out_and_a_cancelled_job(self):
        late = self.state(self.run_job(self.PRINT + "sleep 30", seconds=1))
        self.assertEqual((late["lifecycle"], late[digest.FIELD]), ("timed_out", self.TEXT))
        job = self.service.submit(self.submission(self.PRINT + "sleep 30"))["job_id"]
        process = subprocess.Popen([sys.executable, "-m", "sandbox.jobs.supervisor", str(self.descriptors[-1])], cwd=ROOT)
        try:
            log = self.storage.job_dir(job) / "output" / "stdout" / "00000000.bin"
            for _ in range(400):
                if log.exists():
                    break
                time.sleep(.05)
            self.service.cancel(job)
            process.wait(timeout=30)
        finally:
            process.kill()
            process.wait()
        stopped = self.state(job)
        self.assertEqual((stopped["lifecycle"], stopped[digest.FIELD]), ("cancelled", self.TEXT))

    def test_output_that_the_job_could_not_store_whole_is_named(self):
        job = self.ended()
        self.repository.connection.execute("UPDATE jobs SET output_completeness='partial' WHERE job_id=?", (job,))
        digest.write(self.descriptors[-1])
        self.assertEqual(self.state(job)[digest.FIELD], f"{digest.CUT}\n{self.TEXT}")

    def test_a_status_reads_only_a_small_regular_file_and_never_waits(self):
        job = self.run_job(self.PRINT + "exit 3")
        place = self.file(job)
        elsewhere = Path(self.temp.name) / "elsewhere"
        elsewhere.write_text('"private"')
        for name, change in (("too large", lambda: place.write_text(json.dumps("x" * digest.FILE_BYTES))),
                             ("link", lambda: place.symlink_to(elsewhere)), ("pipe", lambda: os.mkfifo(place)),
                             ("directory", place.mkdir), ("not text", lambda: place.write_text("[1]")),
                             ("missing", lambda: None)):
            with self.subTest(name):
                place.unlink(missing_ok=True)
                change()
                started = time.monotonic()
                self.assertNotIn(digest.FIELD, self.state(job))
                self.assertLess(time.monotonic() - started, .5)
                if name == "directory":
                    place.rmdir()
        place.write_text('"mine"')
        self.assertEqual(self.state(job)[digest.FIELD], "mine")
        with patch.object(digest.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertNotIn(digest.FIELD, self.state(job))

    def test_only_a_wait_that_saw_the_job_fail_looks_again(self):
        run, bad = {"lifecycle": "running"}, {"lifecycle": "failed"}
        done = {**bad, digest.FIELD: "text"}
        for name, states, reads, slept in (
                ("it arrives", [run, bad, bad, done], 4, 2.5), ("never arrives", [run] + [bad] * 99, 9, 4),
                ("nothing to quote", [run, {**bad, digest.FIELD: ""}], 2, 2), ("already ended", [bad], 1, 0),
                ("succeeded", [run, {"lifecycle": "succeeded"}], 2, 2),
                ("matrix parent", [run, {**bad, "children": []}], 2, 2)):
            with self.subTest(name):
                clock, left = [0.0], list(states)
                observer = JobObserver(lambda _: left.pop(0), interval=2.0, clock=lambda: clock[0],
                                       sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
                summary = observer.observe("a" * 32, budget_seconds=60)
                self.assertEqual((len(states) - len(left), clock[0]), (reads, slept))
                self.assertEqual(summary.get(digest.FIELD), "text" if name == "it arrives" else None)

    def test_a_matrix_parent_carries_no_digest_of_its_50_failed_children(self):
        parent = self.service.submit_matrix([self.submission("exit 1", f"cell-{n}", workspace_mode="isolated")
                                             for n in range(50)])["job_id"]
        children = [child["job_id"] for child in self.repository.children(parent)]
        for child in children:
            self.repository.transition(child, Lifecycle.RUNNING)
            self.repository.transition(child, Lifecycle.FAILED, exit_code=1)
        self.service.get(parent)  # The first read records the parent's own end.
        before = self.service.get(parent)
        for child in children:
            self.storage.write_json_atomic(child, f"output/{digest.FILE}", "x" * 4000)
        after = self.state(parent)
        self.assertEqual(len(after["children"]), 50)
        self.assertEqual(len(json.dumps(after)), len(json.dumps(before)))
        self.assertNotIn(digest.FIELD, json.dumps(after))
        self.assertEqual(len(self.state(children[0])[digest.FIELD]), 4000)

    @contextlib.contextmanager
    def status_command(self, job):
        """``status(remote=None, json=False, wait=False)``, the real command, also through a controller."""
        def status(remote=None, **flags):
            printed, args = io.StringIO(), SimpleNamespace(remote=remote, job_id=job, json=flags.pop("json", False), **flags)
            with contextlib.redirect_stdout(printed), contextlib.suppress(SystemExit):
                cmd_job_status(None, args)
            return printed.getvalue()

        def ssh_run(_remote, command, timeout):
            self.assertIn("job-status", command)
            return SimpleNamespace(returncode=0, stdout=status(json=True), stderr="")
        remote = {"provisioned": True}
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={"job_service": self.service}), \
                patch("sandbox.core._remote.ssh_run", side_effect=ssh_run), \
                patch("sandbox.core._remote.get_remote", return_value=remote), \
                patch("sandbox.core._remote.remote_sb_path", return_value="/srv/sb"):
            yield status

    def test_the_status_command_here_and_from_a_controller(self):
        job = self.run_job(self.PRINT + "exit 3")
        with self.status_command(job) as status:
            for name in (None, "vps"):
                with self.subTest(remote=name):
                    self.assertEqual(json.loads(status(name, json=True))[digest.FIELD], self.TEXT)
                    self.assertTrue(status(name).endswith(f"\nexit code 3\n{self.TEXT}\n"), status(name))
            self.assertEqual(json.loads(status(json=True, wait=True))[digest.FIELD], self.TEXT)

    def test_only_the_log_of_a_failed_job_shows_harmless_shapes(self):
        """The record of the job beside the digest follows the strict rules."""
        Path(self.temp.name, "report.txt").write_text("not ok 1 - one\n  error: token: 200\n# fail 1\n")
        with patch.object(supervisor, "collect_artifacts", side_effect=RuntimeError("artifact refused: token=7")):
            job = self.run_job("cat report.txt", artifact_paths=("reports",))
        stored = json.loads(self.repository.snapshot(job)["result_json"])
        self.assertEqual((stored["error"], stored["detail"]), ("RuntimeError", f"artifact refused: token={REDACTED}"))
        with self.status_command(job) as status:
            for name in (None, "vps"):
                with self.subTest(remote=name):
                    state = json.loads(status(name, json=True))
                    self.assertEqual(state["lifecycle"], "failed")
                    self.assertIn("  error: token: 200", state[digest.FIELD].splitlines())
                    self.assertNotIn("token=7", json.dumps(state))
                    self.assertIn("  error: token: 200", status(name).splitlines())
                    self.assertNotIn("token=7", status(name))

    def test_a_wait_prints_it_in_place_of_the_raw_tail(self):
        state = {"job_id": "a" * 32, "lifecycle": "failed", "exit_code": 3, digest.FIELD: self.TEXT}
        for name, extra in (("digest", {}), ("none", {digest.FIELD: None})):
            summary = JobObserver(lambda _: {**state, **extra}, remote="vps", read_tail=lambda _: "raw tail\n").observe(
                "a" * 32, budget_seconds=1)
            text = status_wait_text(summary)
            self.assertEqual(summary["tail_output"], "raw tail\n")
            self.assertEqual((self.TEXT in text, "raw tail" in text), (name == "digest", name == "none"))
            self.assertEqual(digest.FIELD in summary, name == "digest")
            self.assertIn("exit=3", text)


if __name__ == "__main__":
    unittest.main()
