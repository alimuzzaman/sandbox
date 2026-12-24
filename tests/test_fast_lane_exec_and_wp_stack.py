"""Decision 0002: reserved server-exec fast lane and `sb wp --remote --stack`."""
import argparse
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sandbox.application.job_service import JobService
from sandbox.config.job_scheduler import (
    FAST_LANE_SLOTS_ENV, JobSchedulerConfigError, JobSchedulerPolicy, fast_lane_slots_from_env,
    normalize_job_scheduler,
)
from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.scheduler import JobScheduler, WorkspaceBusy, older_candidate
from sandbox.jobs.storage import JobStorage


class FastLaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = JobRepository(Path(self.temp.name) / "jobs.sqlite")
        self.addCleanup(self.repo.close)
        self.scheduler = JobScheduler(self.repo, max_parallel=1, min_free_memory_mb=0,
                                      min_free_disk_mb=0, fast_lane_slots=2)
        self.service = JobService(self.repo, JobStorage(self.temp.name, free_disk_reserve=0), None,
                                  launcher=lambda _: None, scheduler=self.scheduler)
        self.count = 0

    def batch(self, label):
        self.count += 1
        return self.service.submit(JobSubmission(
            "test", self.temp.name, "p", "local", label, ("echo", "x"), 3600,
            SourceIdentity("s"), request_id=f"batch-{self.count}"))

    def exec_job(self, deadline=85, *, project="target-a", marker=True, kind="server-cli",
                 label="server-exec", parent=None):
        self.count += 1
        provenance = {"server_cli.exec_service": "wordpress"} if marker else {}
        return self.repo.accept(JobSubmission(
            kind, "/srv", project, "local", label, ("sb", "host", "exec"), deadline,
            SourceIdentity("s"), request_id=f"exec-{self.count}", parent_job_id=parent,
            execution_policy_provenance=provenance))[0]

    def saturate_with_older_waiter(self):
        running = self.batch("batch-a")
        waiting = self.batch("batch-b")
        self.assertTrue(self.scheduler.holds_slot(running["job_id"]))
        self.assertEqual(self.repo.get(waiting["job_id"])["lifecycle"], "queued")
        return running, waiting

    def test_short_server_exec_starts_while_batch_jobs_saturate_and_skips_fifo(self):
        _, waiting = self.saturate_with_older_waiter()
        fast = self.exec_job(deadline=10)
        self.assertEqual(older_candidate(self.repo.connection, fast), waiting["job_id"])
        self.scheduler.acquire(fast)
        self.assertTrue(self.scheduler.holds_slot(fast["job_id"]))
        slot = self.repo.connection.execute(
            "SELECT slot FROM host_capacity_leases WHERE job_id=?", (fast["job_id"],)).fetchone()[0]
        self.assertLess(slot, 0)
        # The reserved lane does not consume normal capacity.
        self.assertEqual(self.scheduler.free_slots(), 0)
        view = self.scheduler.capacity()
        self.assertEqual((view["in_use"], view["available"], view["max_parallel"]), (1, 0, 1))
        self.assertNotIn("fast_lane_in_use", view)  # capacity keys are a fixed wire shape
        self.assertEqual(self.scheduler.fast_lane(), {
            "fast_lane_slots": 2, "fast_lane_in_use": 1, "fast_lane_error": None,
            "short_lane_slots": 2, "short_lane_in_use": 0, "short_lane_error": None})
        self.assertEqual(self.repo.get(waiting["job_id"])["lifecycle"], "queued")

    def test_server_exec_over_120_seconds_gets_no_reserved_slot(self):
        self.saturate_with_older_waiter()
        slow = self.exec_job(deadline=121)
        with self.assertRaises(WorkspaceBusy) as caught:
            self.scheduler.acquire(slow)
        self.assertEqual(caught.exception.kind, "capacity")
        self.assertFalse(self.scheduler.is_admitted(slow["job_id"]))

    def test_only_a_marked_top_level_server_exec_is_eligible(self):
        self.saturate_with_older_waiter()
        for job in (self.exec_job(marker=False, project="a"),
                    self.exec_job(kind="test", project="b"),
                    self.exec_job(label="server-cli", project="c")):
            with self.assertRaises(WorkspaceBusy):
                self.scheduler.acquire(job)
            self.assertFalse(self.scheduler.is_admitted(job["job_id"]))

    def control_job(self, argv=("/srv/sb", "host", "follow", "status", "--remote", "r"), *,
                    deadline=120, marker=True, parent=None, project="control"):
        self.count += 1
        provenance = {"server_cli.target_identity": "target"} if marker else {}
        return self.repo.accept(JobSubmission(
            "server-cli", "/srv", project, "local", "server-cli", tuple(argv), deadline,
            SourceIdentity("s"), request_id=f"control-{self.count}", parent_job_id=parent,
            execution_policy_provenance=provenance))[0]

    def test_short_follow_control_command_takes_a_reserved_slot(self):
        # A follow status queued behind follow builds (position 4) on a busy server.
        _, waiting = self.saturate_with_older_waiter()
        for action in ("status", "pause", "resume", "run-now", "kick", "key"):
            with self.subTest(action):
                job = self.control_job(("/srv/sb", "host", "follow", action), project=action)
                self.scheduler.acquire(job)
                self.assertTrue(self.scheduler.holds_slot(job["job_id"]))
                self.scheduler.release(job["job_id"])
        self.assertEqual(self.repo.get(waiting["job_id"])["lifecycle"], "queued")

    def test_a_kick_that_meets_another_poll_soon_frees_the_lease_the_commands_share(self):
        # On a server every one of these commands runs in one project: one lease for all.
        from sandbox.hosting.follow import store as follow_store, tick as follow_tick
        store = follow_store.FollowStore(Path(self.temp.name) / "follow")
        kick, second, pause = (self.control_job(("/srv/sb", "host", "follow", action))
                               for action in ("kick", "kick", "pause"))
        now = [0.0]
        clock = mock.Mock(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        with store.host_lock(), mock.patch.object(follow_store, "time", clock), \
                mock.patch.object(follow_tick, "FollowStore", return_value=store):  # The timer polls.
            for job, waiting in ((kick, (second, pause)), (second, (pause,))):
                self.scheduler.acquire(job)
                for other in waiting:
                    with self.assertRaises(WorkspaceBusy):
                        self.scheduler.acquire(other)
                self.assertEqual(follow_tick.run_here("dev")["status"], "skipped_busy")
                self.scheduler.release(job["job_id"])
            self.scheduler.acquire(pause)
        self.assertTrue(self.scheduler.holds_slot(pause["job_id"]))
        self.assertLess(now[0], 10)

    def test_other_server_cli_commands_wait_their_turn(self):
        self.saturate_with_older_waiter()
        for label, job in (
                ("follow add", self.control_job(("/srv/sb", "host", "follow", "add"), project="a")),
                ("follow apply", self.control_job(("/srv/sb", "host", "follow", "apply"), project="b")),
                ("stack up", self.control_job(("/srv/sb", "host", "stack", "up"), project="c")),
                ("over 120 s", self.control_job(deadline=121, project="d")),
                ("no binding", self.control_job(marker=False, project="e"))):
            with self.subTest(label):
                with self.assertRaises(WorkspaceBusy):
                    self.scheduler.acquire(job)
                self.assertFalse(self.scheduler.is_admitted(job["job_id"]))

    def test_floor_breach_still_pauses_fast_lane_exec(self):
        self.saturate_with_older_waiter()
        fast = self.exec_job(deadline=10)
        with mock.patch.object(JobScheduler, "_resource_floor_available", return_value=False):
            with self.assertRaises(WorkspaceBusy) as caught:
                self.scheduler.acquire(fast)
        self.assertEqual(caught.exception.kind, "floor")
        self.assertFalse(self.scheduler.is_admitted(fast["job_id"]))

    def test_instance_claim_still_applies_to_fast_lane_exec(self):
        fast = self.exec_job(deadline=10)
        with mock.patch("sandbox.jobs.exec_reaper.BOUND_KINDS", frozenset({"server-cli"})), \
                mock.patch("sandbox.jobs.exec_reaper.claim_instance",
                           return_value="instance is busy") as claim:
            with self.assertRaises(WorkspaceBusy):
                self.scheduler.acquire(fast)
        claim.assert_called_once()
        self.assertFalse(self.scheduler.is_admitted(fast["job_id"]))

    def test_reserved_slot_cap_queues_the_third_exec(self):
        self.saturate_with_older_waiter()
        first, second = self.exec_job(project="a"), self.exec_job(project="b")
        third = self.exec_job(project="c")
        self.scheduler.acquire(first)
        self.scheduler.acquire(second)
        with self.assertRaises(WorkspaceBusy) as caught:
            self.scheduler.acquire(third)
        self.assertEqual(caught.exception.kind, "capacity")
        self.assertEqual(self.scheduler.fast_lane()["fast_lane_in_use"], 2)
        # A finished exec frees its reserved slot for the next one.
        self.repo.transition(first["job_id"], Lifecycle.RUNNING)
        self.repo.transition(first["job_id"], Lifecycle.SUCCEEDED)
        self.scheduler.acquire(third)
        self.assertTrue(self.scheduler.holds_slot(third["job_id"]))

    def test_zero_fast_lane_slots_disables_the_lane(self):
        self.scheduler.fast_lane_slots = 0
        self.saturate_with_older_waiter()
        with self.assertRaises(WorkspaceBusy):
            self.scheduler.acquire(self.exec_job())

    def test_unpinned_scheduler_reads_the_slot_count_from_the_environment(self):
        self.scheduler.fast_lane_slots = None
        self.saturate_with_older_waiter()
        with mock.patch.dict("os.environ", {FAST_LANE_SLOTS_ENV: "0"}):
            self.assertEqual(self.scheduler.fast_lane()["fast_lane_slots"], 0)
            with self.assertRaises(WorkspaceBusy):
                self.scheduler.acquire(self.exec_job(project="a"))
        with mock.patch.dict("os.environ", {FAST_LANE_SLOTS_ENV: "1"}):
            fast = self.exec_job(project="b")
            self.scheduler.acquire(fast)
            self.assertTrue(self.scheduler.holds_slot(fast["job_id"]))

    def test_invalid_environment_value_reserves_no_slot_and_says_why(self):
        self.scheduler.fast_lane_slots = None
        self.saturate_with_older_waiter()
        with mock.patch.dict("os.environ", {FAST_LANE_SLOTS_ENV: "9"}):
            with self.assertRaises(WorkspaceBusy) as caught:
                self.scheduler.acquire(self.exec_job())
            self.assertEqual(caught.exception.kind, "capacity")
            self.assertEqual(self.scheduler.fast_lane(), {
                "fast_lane_slots": 0, "fast_lane_in_use": 0,
                "fast_lane_error": "job_policy_invalid_fast_lane_slots",
                "short_lane_slots": 2, "short_lane_in_use": 0, "short_lane_error": None})
            # Normal admission and the v28 capacity view are untouched.
            self.assertIsNone(self.scheduler.capacity()["policy_error"])

    def test_nested_job_cannot_borrow_a_reserved_slot(self):
        fast = self.exec_job(deadline=10)
        self.scheduler.acquire(fast)
        self.repo.transition(fast["job_id"], Lifecycle.RUNNING)
        self.batch("batch-a")  # takes the one normal slot
        child = self.repo.accept(JobSubmission(
            "test", "/srv", "target-a", "local", "inner", ("echo", "x"), 60,
            SourceIdentity("s"), request_id="child", parent_job_id=fast["job_id"]))[0]
        self.assertFalse(self.scheduler.can_borrow(child["job_id"]))
        with self.assertRaises(WorkspaceBusy) as caught:
            self.scheduler.acquire(child)
        self.assertEqual(caught.exception.kind, "capacity")
        self.assertFalse(self.scheduler.is_admitted(child["job_id"]))


V28_POLICY_KEYS = {"max_parallel", "min_free_memory_mb", "min_free_disk_mb"}
V28_CAPACITY_KEYS = V28_POLICY_KEYS | {"in_use", "available", "queued", "policy_error"}


class FastLanePolicyTests(unittest.TestCase):
    """The slot count lives in the environment, never in the v28 policy shape."""

    def test_policy_mapping_always_keeps_the_three_key_v28_shape(self):
        self.assertEqual(set(JobSchedulerPolicy().as_mapping()), V28_POLICY_KEYS)
        self.assertEqual(set(normalize_job_scheduler({"max_parallel": 4}).as_mapping()),
                         V28_POLICY_KEYS)
        for value in ("0", "4"):
            with mock.patch.dict("os.environ", {FAST_LANE_SLOTS_ENV: value}):
                self.assertEqual(set(JobSchedulerPolicy().as_mapping()), V28_POLICY_KEYS)

    def test_policy_block_refuses_fast_lane_slots_like_a_v28_runtime(self):
        # A v28 runtime refuses the key; so does this one, so nothing ever
        # writes a block that a rolled-back binary cannot parse.
        with self.assertRaises(JobSchedulerConfigError) as caught:
            normalize_job_scheduler({"fast_lane_slots": 2})
        self.assertEqual(caught.exception.code, "job_policy_unknown_key")

    def test_capacity_view_keeps_the_v28_key_set_for_any_slot_count(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = JobRepository(Path(temp.name) / "jobs.sqlite")
        self.addCleanup(repo.close)
        for value in ("0", "4"):
            with mock.patch.dict("os.environ", {FAST_LANE_SLOTS_ENV: value}):
                self.assertEqual(set(JobScheduler(repo).capacity()), V28_CAPACITY_KEYS)

    def test_environment_slot_count_is_bounded(self):
        self.assertEqual(fast_lane_slots_from_env({}), 2)
        self.assertEqual(fast_lane_slots_from_env({FAST_LANE_SLOTS_ENV: " "}), 2)
        self.assertEqual(fast_lane_slots_from_env({FAST_LANE_SLOTS_ENV: "0"}), 0)
        self.assertEqual(fast_lane_slots_from_env({FAST_LANE_SLOTS_ENV: " 4 "}), 4)
        for bad in ("-1", "5", "two", "1.5", "+1", "\u0663"):
            with self.assertRaises(JobSchedulerConfigError) as caught:
                fast_lane_slots_from_env({FAST_LANE_SLOTS_ENV: bad})
            self.assertEqual(caught.exception.code, "job_policy_invalid_fast_lane_slots")

    def test_job_policy_command_never_writes_or_returns_fast_lane_slots(self):
        from sandbox.commands import job_policy
        written = {}
        with mock.patch.dict("os.environ", {FAST_LANE_SLOTS_ENV: "4"}), \
                mock.patch("sandbox.jobs.scheduler.host_scheduler_policy",
                           side_effect=[JobSchedulerPolicy(), JobSchedulerPolicy(3, 512, 2048)]), \
                mock.patch("sandbox.jobs.scheduler.check_host_policy_write"), \
                mock.patch("sandbox.core._config._local_yaml", return_value={}), \
                mock.patch("sandbox.core._config._write_local_yaml", side_effect=written.update), \
                mock.patch("sandbox.application.context.durable_job_dependencies",
                           return_value={"job_service": None}):
            payload = job_policy._local({"max_parallel": 3}, True)
        self.assertEqual(payload["status"], "updated")
        self.assertEqual(set(payload["policy"]), V28_POLICY_KEYS)
        self.assertEqual(set(written["jobs"]["scheduler"]), V28_POLICY_KEYS)


class StackWpTests(unittest.TestCase):
    def args(self, **overrides):
        values = dict(remote="xspeed-dev", stack="pr-12", service=None, timeout=60, json=False,
                      run_async=False, allow_missing=False, project_dir=None,
                      passthrough=["--", "core", "version"])
        values.update(overrides)
        return argparse.Namespace(**values)

    def run_wp(self, args):
        from sandbox.commands import wp
        with mock.patch.object(wp.os, "execv") as execv, \
                mock.patch("sandbox.remote_runtime.verdict.strict_requested", return_value=False):
            wp.cmd_wp({}, args)
        return execv

    def test_stack_routes_to_host_exec_with_wp_argv(self):
        execv = self.run_wp(self.args())
        execv.assert_called_once()
        program, argv = execv.call_args[0]
        self.assertTrue(argv[1].endswith("/sb"))
        self.assertEqual(argv[2:], [
            "host", "exec", "--remote", "xspeed-dev", "--name", "pr-12",
            "--service", "wordpress", "--timeout", "60", "--", "wp", "core", "version"])

    def test_stack_forwards_service_json_and_trailing_args_without_separator(self):
        execv = self.run_wp(self.args(service="wp", json=True, timeout=30,
                                      passthrough=["option", "get", "home"]))
        argv = execv.call_args[0][1]
        self.assertEqual(argv[argv.index("--service") + 1], "wp")
        self.assertIn("--json", argv)
        self.assertEqual(argv[argv.index("--timeout") + 1], "30")
        self.assertEqual(argv[-4:], ["wp", "option", "get", "home"])

    def test_the_stdin_options_of_the_hint_reach_host_exec(self):
        # host exec's hint names them, so `sb wp --stack` must take them too.
        argv = self.run_wp(self.args(exec_without_input=True)).call_args[0][1]
        self.assertLess(argv.index("--no-stdin"), argv.index("--"))
        argv = self.run_wp(self.args(exec_stdin_wait=20)).call_args[0][1]
        self.assertEqual(argv[argv.index("--stdin-wait"):argv.index("--")], ["--stdin-wait", "20"])

    def test_default_timeout_stays_inside_the_fast_lane(self):
        from sandbox.hosting.host_exec import SERVER_POST_COMMAND_SECONDS
        from sandbox.jobs.scheduler import FAST_LANE_MAX_DEADLINE_SECONDS
        self.assertLessEqual(60 + SERVER_POST_COMMAND_SECONDS, FAST_LANE_MAX_DEADLINE_SECONDS)

    def test_stack_without_remote_is_refused(self):
        from sandbox.commands import wp
        with mock.patch.object(wp.os, "execv") as execv:
            with self.assertRaises(SystemExit) as caught:
                wp.cmd_wp({}, self.args(remote=None))
        self.assertEqual(caught.exception.code, 2)
        execv.assert_not_called()

    def test_stack_only_options_and_unsupported_modes_are_refused(self):
        from sandbox.commands import wp
        for args in (self.args(stack=None, service="wordpress"),
                     self.args(stack=None, json=True),
                     self.args(stack=None, exec_without_input=True),
                     self.args(stack=None, exec_stdin_wait=9),
                     self.args(run_async=True), self.args(allow_missing=True),
                     self.args(project_dir="/p"), self.args(stack="-bad"),
                     self.args(passthrough=["--"]), self.args(passthrough=["wp", "core"])):
            with mock.patch.object(wp.os, "execv") as execv, \
                    mock.patch("sandbox.remote_runtime.verdict.strict_requested", return_value=False):
                with self.assertRaises(SystemExit):
                    wp.cmd_wp({}, args)
            execv.assert_not_called()

    def test_strict_runtime_is_forwarded(self):
        from sandbox.commands import wp
        with mock.patch.object(wp.os, "execv") as execv, \
                mock.patch("sandbox.remote_runtime.verdict.strict_requested", return_value=True):
            wp.cmd_wp({}, self.args())
        self.assertEqual(execv.call_args[0][1][2:4], ["--strict-runtime", "host"])

    def test_cli_wp_help_lists_stack_service_and_json(self):
        import sys
        from tests.subprocess_support import run_test_process, synthetic_environment
        root = Path(__file__).resolve().parents[1]
        result = run_test_process([sys.executable, str(root / "sb"), "wp", "--help"],
                                  env=synthetic_environment(), cwd=str(root),
                                  capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for option in ("--stack SLUG", "--service SERVICE", "--json"):
            self.assertIn(option, result.stdout)


if __name__ == "__main__":
    unittest.main()
