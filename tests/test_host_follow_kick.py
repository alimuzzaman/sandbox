"""`sb host follow kick`: what the caller sees while the server polls and builds."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands import host_follow_kick as kick
from sandbox.hosting import server_cli_dispatch, server_cli_here

HEADS = {"hub": "a" * 40}
NEWER = {"hub": "b" * 40}
JOINED = {"joined": True, "control_transport": "tailscale"}


def args(**fields):
    base = {"cmd": "host", "action": "follow", "image_action": "kick", "remote": "box", "name": "dev",
            "here": False, "wait": True, "max_wait": None, "json": True, "timeout": None, "request_id": None,
            "project_dir": None, "template": None,
            "_server_cli_argv": ["host", "follow", "kick", "--remote", "box", "--name", "dev", "--wait"]}
    return SimpleNamespace(**{**base, **fields})


def poll(reason, action="skip", attempt=None, **fields):
    return {"ok": True, "action": "follow-kick", "poll": {"action": action, "reason": reason, **fields},
            "attempt": attempt}


def started(job="job-1", heads=HEADS):
    return poll("submitted", "start", {"job_id": job, "heads": heads}, job_id=job, heads=heads)


def running(job="job-0", heads=HEADS):
    return poll("attempt_running", attempt={"job_id": job, "heads": heads, "status": "running"})


class Jobs:
    """The server's jobs: how each wait ends, what each job printed, and a clock the waits move."""

    def __init__(self, **ends):
        self.ends, self.now, self.waits, self.sleeps = ends, 0.0, [], []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def observe(self, job_id, *, budget_seconds):
        self.waits.append((job_id, budget_seconds))
        end = self.ends[job_id.replace("-", "_")]
        self.now += min(end.get("takes", 10), budget_seconds)
        if end.get("takes", 10) > budget_seconds:
            return {"ok": False, "status": "pending"}
        ok = end.get("result", {}).get("status", "succeeded") == "succeeded"
        return {"ok": ok, "status": "succeeded" if ok else "failed"}

    def read_tail(self, job_id):
        return self.ends[job_id.replace("-", "_")].get("log", "")


class KickTests(unittest.TestCase):
    def kick(self, answers, jobs=None, *, limit=480, wait=True, **fields):
        self.jobs, answers = jobs or Jobs(), list(answers)
        self.server = kick._Server(args(**fields))
        self.server._jobs = (self.jobs, None)
        self.server.kick = lambda _seconds: answers.pop(0) if len(answers) > 1 else answers[0]
        self.server.result = lambda job_id: self.jobs.ends[job_id.replace("-", "_")].get("result")
        return kick._kick(self.server, "dev", wait=wait, limit=limit, clock=self.jobs.clock, sleep=self.jobs.sleep)

    def test_new_commits_are_built_and_the_result_says_so(self):
        payload, code = self.kick([started()], Jobs(job_1={"result": {"status": "succeeded"}, "takes": 200}))
        self.assertEqual(code, 0)
        self.assertEqual(payload, {
            "ok": True, "action": "follow-kick", "stack": "dev", "result": "applied", "seconds": 200.0,
            "heads": HEADS, "log_cmd": "sb job-output job-1 --remote box --tail-bytes 8192"})

    def test_nothing_new(self):
        for reason in ("up_to_date", "unused_change"):
            payload, code = self.kick([poll(reason, heads=HEADS)])
            self.assertEqual((code, payload["result"], payload["reason"], payload["heads"]),
                             (0, "unchanged", reason, HEADS))

    def test_a_running_build_is_joined_and_newer_commits_are_built_after_it(self):
        ends = {"job_0": {"takes": 60}, "job_1": {"takes": 60, "result": {"status": "succeeded"}}}
        payload, code = self.kick([running(), started(heads=NEWER)], Jobs(**ends))
        self.assertEqual((code, payload["result"], payload["heads"]), (0, "applied", NEWER))
        self.assertEqual([job for job, _ in self.jobs.waits], ["job-0", "job-1"])
        # The joined build already had the newest commits.
        payload, code = self.kick([running(), poll("up_to_date", heads=HEADS)], Jobs(**ends))
        self.assertEqual((code, payload["result"]), (0, "applied"))
        # A replayed submission is an older build too.
        replayed = poll("submitted", "start", {"job_id": "job-0", "heads": HEADS}, job_id="job-0", replayed=True)
        self.assertEqual(self.kick([replayed, started(heads=NEWER)], Jobs(**ends))[0]["heads"], NEWER)

    def test_the_wait_ends_with_75_and_a_command_that_is_safe_to_repeat(self):
        for answer, job in ((started(), "job-1"), (running(), "job-0")):
            jobs = Jobs(job_0={"takes": 900}, job_1={"takes": 900})
            payload, code = self.kick([answer], jobs, limit=120)
            self.assertEqual((code, payload["result"], payload["ok"]), (75, "still_running", False))
            self.assertEqual(payload["wait_cmd"], "sb host follow kick --name dev --wait --remote box")
            self.assertIn(job, payload["log_cmd"])
            self.assertEqual(jobs.now, 120)

    def test_the_whole_call_stays_inside_its_limit(self):
        ends = {"job_0": {"takes": 100}, "job_1": {"takes": 900}}
        payload, code = self.kick([running(), started()], Jobs(**ends), limit=150)
        self.assertEqual((code, self.jobs.now, self.jobs.waits[-1]), (75, 150, ("job-1", 50)))
        payload, code = self.kick([running()], Jobs(job_0={"takes": 150}), limit=150)
        self.assertEqual((code, payload["reason"]), (75, "newer_commits_not_checked"))

    def test_a_held_stack_is_tried_again_and_reported_when_time_is_up(self):
        payload, code = self.kick([poll("target_lease_held"), poll("poll_running"), started()],
                                  Jobs(job_1={"result": {"status": "succeeded"}}))
        self.assertEqual((code, payload["result"], self.jobs.sleeps), (0, "applied", [15, 15]))
        payload, code = self.kick([poll("target_lease_held")], limit=60)
        self.assertEqual((code, payload["result"], payload["reason"]), (75, "still_running", "target_lease_held"))
        self.assertLessEqual(self.jobs.now, 60)
        # A build that met a busy stack did not fail.
        payload, code = self.kick([started("job-0"), started()], Jobs(
            job_0={"result": {"status": "busy", "reason": "stack_reaping"}}, job_1={"result": {"status": "succeeded"}}))
        self.assertEqual((code, payload["result"]), (0, "applied"))

    def test_a_failed_build_gives_its_reason_and_the_last_lines_of_the_right_log(self):
        log = "".join(f"line {n}\n" for n in range(40))
        payload, code = self.kick([started()], Jobs(
            job_1={"result": {"status": "failed", "reason": "follow_prepare_failed: prepare exited 2"},
                   "log": log + '{"action": "follow-apply", "ok": false}\n'}))
        self.assertEqual((code, payload["result"], payload["reason"]),
                         (1, "failed", "follow_prepare_failed: prepare exited 2"))
        self.assertEqual(payload["log_tail"], [f"line {n}" for n in range(25, 40)])
        payload, code = self.kick([started()], Jobs(
            job_1={"result": {"status": "failed", "reason": "stack_apply_failed: exit 1", "apply_job_id": "job-9"}},
            job_9={"log": "container web is unhealthy\n"}))
        self.assertEqual((payload["log_tail"], payload["log_cmd"]), (
            ["container web is unhealthy"], "sb job-output job-9 --remote box --tail-bytes 8192"))

    def test_commits_that_failed_before_are_shown_and_not_built(self):
        attempt = {"job_id": "job-1", "status": "failed", "reason": "follow_prepare_failed: x"}
        payload, code = self.kick([poll("waiting_after_failure", attempt=attempt, heads=HEADS)],
                                  Jobs(job_1={"log": "npm ERR!\n"}))
        self.assertEqual((code, payload["reason"], payload["log_tail"]), (1, "follow_prepare_failed: x", ["npm ERR!"]))
        self.assertEqual(payload["next_cmd"], "sb host follow run-now --name dev --remote box")
        retire = poll("follow_predecessor_not_owned", attempt=attempt, next_command="sb host retire-delivery")
        self.assertEqual(self.kick([retire], Jobs(job_1={}))[0]["next_cmd"], "sb host retire-delivery")

    def test_everything_else_is_a_failure_with_its_reason(self):
        for answer, reason in ((poll("fetch_failed", error="Permission denied"), "fetch_failed"),
                               (poll("stack_removed", "pause"), "stack_removed"),
                               (poll("submission_refused", "start"), "submission_refused"),
                               (poll("stack_expired"), "stack_expired"),
                               ({"ok": False, "code": "follow_paused", "error": "resume it"}, "follow_paused")):
            payload, code = self.kick([answer])
            self.assertEqual((code, payload["result"], payload["reason"]), (1, "failed", reason))
        payload, code = self.kick([{"ok": False, "acceptance": "unknown", "code": "server_cli_acceptance_unknown"}])
        self.assertEqual((code, payload["result"]), (75, "unknown"))
        self.assertIn("wait_cmd", payload)

    def test_a_build_whose_answer_cannot_be_read_is_unknown(self):
        for end in ("succeeded", "failed"):
            jobs = Jobs(job_1={"log": "x"})
            jobs.observe = lambda job_id, budget_seconds: {"ok": end == "succeeded", "status": end, "error": None}
            payload, code = self.kick([started()], jobs)
            self.assertEqual((code, payload["result"], payload["reason"]), (75, "unknown", "build_answer_unreadable"))
            self.assertIn("wait_cmd", payload)

    def test_a_poll_out_of_time_is_tried_again_and_never_a_failure(self):
        payload, code = self.kick([poll("poll_timeout"), running(), poll("up_to_date")], Jobs(job_0={}))
        self.assertEqual((code, payload["result"]), (0, "applied"))
        self.assertEqual(self.kick([poll("poll_timeout")], limit=60)[1], 75)
        payload, code = self.kick([poll("poll_no_answer", error="exit 1: Killed")])
        self.assertEqual((code, payload["result"], payload["error"]), (75, "unknown", "exit 1: Killed"))
        broke = poll("follow_store_busy", "error", {"job_id": None, "heads": HEADS, "status": "submitting"})
        self.assertEqual(self.kick([broke], limit=60)[1], 75)
        self.assertEqual(self.kick([poll("follow_store_busy", "error")], limit=60)[1], 1)

    def test_an_apply_that_outlives_its_build_is_followed_to_its_own_end(self):
        late = {"status": "unknown", "reason": "follow_apply_wait_deadline", "apply_job_id": "job-9"}
        again = poll("waiting_after_failure", attempt={**late, "job_id": "job-1", "heads": HEADS}, heads=HEADS)
        for answer in (started(), again):
            for apply, result, code in (({"takes": 9000}, "still_running", 75), ({}, "applied", 0),
                                        ({"result": {"status": "failed"}, "log": "unhealthy"}, "failed", 1)):
                payload, exit_code = self.kick([answer], Jobs(job_1={"result": late}, job_9=apply))
                self.assertEqual((payload["result"], exit_code), (result, code))
                self.assertIn("job-9", payload["log_cmd"])
        self.assertEqual((payload["reason"], payload["log_tail"]), ("stack_apply_failed", ["unhealthy"]))
        self.assertIn("run-now", payload["next_cmd"])

    def test_a_lease_nobody_gives_back_ends_the_waiting(self):
        payload, code = self.kick([poll("target_lease_held", busy_seconds=4 * 3600)])
        self.assertEqual((code, payload["result"], payload["next_cmd"], self.jobs.sleeps),
                         (1, "failed", "sb host busy --remote box", []))
        self.assertIn("host_apply_lease_held", payload["error"])
        payload, code = self.kick([poll("target_lease_held", busy_seconds=3600)], limit=30)
        self.assertEqual((code, payload["next_cmd"]), (75, "sb host busy --remote box"))

    def test_without_wait_it_only_says_what_was_found(self):
        payload, code = self.kick([started()], wait=False)
        self.assertEqual((code, payload["result"], self.jobs.waits), (0, "started", []))
        self.assertIn("wait_cmd", payload)
        self.assertEqual(self.kick([poll("poll_running")], wait=False)[1], 75)


class CommandTests(unittest.TestCase):
    """The whole command on the caller's side, down to what is submitted."""

    def run_kick(self, namespace, *, result=None, receipt=None, error=None, probe=None):
        self.submitted, jobs = [], SimpleNamespace(
            observe=lambda job_id, budget_seconds: {"ok": True, "status": "succeeded"}, read_tail=lambda _job: "")

        def submit(_remote, argv, **options):
            self.submitted.append((list(argv), options))
            if error:
                raise error
            return receipt or {"ok": True, "job_id": "c" * 32}
        out, err = io.StringIO(), io.StringIO()
        with patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                patch("sandbox.core._remote.ssh_run", return_value=probe), \
                patch.object(server_cli_dispatch, "control_source_checkout", return_value=Path(__file__).parent), \
                patch("sandbox.application.server_cli_source_repair.dispatch_if_selected", return_value=False), \
                patch("sandbox.application.server_cli.server_cli_context_if_selected", return_value=None), \
                patch("sandbox.application.server_cli.dispatch_server_cli", side_effect=submit), \
                patch("sandbox.hosting.host_wait._observer", return_value=(jobs, None)), \
                patch("sandbox.hosting.host_wait._command_result", return_value=result), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                self.assertIs(server_cli_dispatch.dispatch_host_if_selected(namespace), True)
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_the_server_gets_one_short_job_without_the_waiting(self):
        code, out = self.run_kick(args(max_wait=60), result=poll("up_to_date", heads=HEADS))
        self.assertEqual((code, json.loads(out)["result"]), (0, "unchanged"))
        (argv, options), = self.submitted
        self.assertEqual(argv, ["host", "follow", "kick", "--remote", "box", "--name", "dev", "--json"])
        self.assertEqual(options["timeout_seconds"], 120)

    def test_text_output(self):
        code, out = self.run_kick(args(json=False), result=poll("up_to_date", heads=HEADS))
        self.assertEqual(code, 0)
        self.assertRegex(out, r"^dev: nothing new to build \(\d+\.\d s\)\n  hub aaaaaaaaaaaa\nreason: up_to_date\n$")

    def test_a_server_that_does_not_know_the_command_is_named(self):
        old = SimpleNamespace(returncode=2, stdout="", stderr="error: argument image_action: invalid choice: 'kick' (")
        for probe, reason, exit_code in ((old, "follow_kick_unsupported", 1),
                                         (SimpleNamespace(returncode=1, stdout="", stderr="refused"),
                                          "server_cli_acceptance_unknown", 75)):
            code, out = self.run_kick(args(), error=RuntimeError("no receipt"), probe=probe)
            self.assertEqual((code, json.loads(out)["reason"]), (exit_code, reason))
            self.assertEqual(len(self.submitted), 1)

    def test_a_wrong_limit_or_name_submits_nothing(self):
        for fields in ({"max_wait": 0}, {"max_wait": 7201}, {"name": "Bad Name"}, {"name": None}):
            with self.subTest(fields):
                self.assertEqual(self.run_kick(args(**fields))[0], 2)
                self.assertEqual(self.submitted, [])

    def test_here_uses_the_local_owner_job_in_the_fast_lane(self):
        seen = []

        def local(namespace):
            seen.append((namespace._server_cli_argv, namespace.timeout))
            return poll("up_to_date", heads=HEADS)
        with patch.object(server_cli_here, "run", side_effect=local):
            code, out = self.run_kick(args(here=True, remote=None))
        self.assertEqual((code, json.loads(out)["result"], self.submitted), (0, "unchanged", []))
        self.assertEqual(seen, [(["host", "follow", "kick", "--here", "--name", "dev", "--json"], 120)])
        with patch.object(server_cli_here, "run", side_effect=server_cli_here.HereRefusal("host_here_owner_unavailable", "no")):
            code, out = self.run_kick(args(here=True, remote=None))
        self.assertEqual((code, json.loads(out)["reason"]), (1, "host_here_owner_unavailable"))

    def test_a_kick_job_whose_answer_cannot_be_read_is_unknown(self):
        code, out = self.run_kick(args(), result=None)
        payload = json.loads(out)
        self.assertEqual((code, payload["result"], payload["reason"]), (75, "unknown", "kick_answer_unreadable"))
        self.assertEqual(payload["wait_cmd"], "sb host follow kick --name dev --wait --remote box")
        for reason in ("host_here_output_unavailable", "host_here_result_unreadable"):
            with patch.object(server_cli_here, "run", side_effect=server_cli_here.HereRefusal(reason, "x", job_id="j")):
                code, out = self.run_kick(args(here=True, remote=None))
            self.assertEqual((code, json.loads(out)["result"], json.loads(out)["reason"]), (75, "unknown", reason))

    def test_here_the_kick_job_is_waited_for_no_longer_than_asked(self):
        now = [0.0]

        def local(namespace):
            return server_cli_here._submit_and_wait(
                namespace, ["job-start", "--timeout", "120"], "r", submit=lambda _argv: "e" * 32,
                view=lambda _job: {"lifecycle": "queued"}, output=None, clock=lambda: now[0],
                sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        with patch.object(server_cli_here, "run", side_effect=local):
            code, out = self.run_kick(args(here=True, remote=None, max_wait=20))
        self.assertEqual((code, json.loads(out)["result"]), (75, "unknown"))
        self.assertLess(now[0], 25)

    def test_inside_the_servers_job_the_command_goes_to_its_handler(self):
        with patch("sandbox.application.server_cli.server_cli_context_if_selected", return_value=object()):
            self.assertFalse(kick.run(args()))


if __name__ == "__main__":
    unittest.main()
