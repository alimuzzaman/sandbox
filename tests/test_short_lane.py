"""Decision 0015: a reserved short lane for short top-level exec jobs, and
queue reasons that name why a job waits."""
import tempfile
import unittest
from unittest import mock

from sandbox.config.job_scheduler import (
    SHORT_LANE_SLOTS_ENV, JobSchedulerConfigError, short_lane_slots_from_env,
)
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.scheduler import (
    LEGACY_BUSY_REASON, SHORT_LANE_MAX_DEADLINE_SECONDS, SHORT_LANE_MAX_GRACE_SECONDS,
    SHORT_LANE_SLOT_BASE, WorkspaceBusy,
    older_candidate, short_lane_eligible,
)
from tests.test_job_queue_fifo import Host


class ShortLaneCase(unittest.TestCase):
    slots = 1

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.host = Host(self.temp.name, slots=self.slots)
        self.host.scheduler.short_lane_slots = 2
        self.count = 0

    def tearDown(self):
        self.host.close()
        self.temp.cleanup()

    def short(self, deadline=120, *, kind="exec", label=None, grace=20):
        """A setup-style step: `sb job-start --timeout N -- python3 ... info`."""
        self.count += 1
        row = self.host.service.submit(JobSubmission(
            kind, self.host.root, "setup", "local", label or f"step-{self.count}",
            ("python3", "-I", "add-site-server.py", "info"), deadline, SourceIdentity("s"),
            request_id=f"short-{self.count}", cancel_grace_seconds=grace))
        return row["job_id"]

    def slot(self, job_id):
        row = self.host.repo.connection.execute(
            "SELECT slot FROM host_capacity_leases WHERE job_id=?", (job_id,)).fetchone()
        return None if row is None else row[0]

    def saturate(self):
        """Long applies hold every normal slot and an older one waits."""
        holder = self.host.submit("apply-a")
        waiting = self.host.submit("apply-b")
        self.assertIn(holder, self.host.launched)
        self.assertEqual(self.host.state(waiting), ("queued", "capacity_busy"))
        return holder, waiting


class ShortLaneAdmissionTests(ShortLaneCase):
    def test_a_short_exec_starts_while_long_jobs_hold_every_slot(self):
        _, waiting = self.saturate()
        step = self.short()
        self.assertIn(step, self.host.launched)
        self.assertLessEqual(self.slot(step), -(SHORT_LANE_SLOT_BASE + 1))
        # The lane adds slots; normal capacity and the older waiter are untouched.
        self.assertEqual(self.host.scheduler.free_slots(), 0)
        self.assertEqual(self.host.scheduler.capacity()["in_use"], 1)
        self.assertEqual(self.host.state(waiting), ("queued", "capacity_busy"))
        view = self.host.scheduler.fast_lane()
        self.assertEqual((view["short_lane_slots"], view["short_lane_in_use"],
                          view["fast_lane_in_use"]), (2, 1, 0))

    def test_a_longer_deadline_waits_for_capacity_and_says_so(self):
        self.saturate()
        step = self.short(deadline=SHORT_LANE_MAX_DEADLINE_SECONDS + 1)
        self.assertNotIn(step, self.host.launched)
        self.assertEqual(self.host.state(step), ("queued", "capacity_busy"))

    def test_a_long_cancel_grace_gets_no_lane_slot(self):
        # The lane bound is the deadline plus the grace the supervisor waits.
        self.saturate()
        self.assertIn(self.short(grace=SHORT_LANE_MAX_GRACE_SECONDS), self.host.launched)
        step = self.short(grace=SHORT_LANE_MAX_GRACE_SECONDS + 1)
        self.assertNotIn(step, self.host.launched)
        self.assertFalse(short_lane_eligible(self.host.repo.connection, step))

    def test_the_limit_is_inclusive(self):
        self.saturate()
        self.assertIn(self.short(deadline=SHORT_LANE_MAX_DEADLINE_SECONDS), self.host.launched)

    def test_only_top_level_exec_jobs_are_eligible(self):
        self.saturate()
        other = self.short(kind="test")
        self.assertNotIn(other, self.host.launched)
        parent = self.host.repo.accept(JobSubmission(
            "exec", self.host.root, "setup", "local", "parent", ("true",), 60,
            SourceIdentity("s"), request_id="parent"))[0]
        child = self.host.repo.accept(JobSubmission(
            "exec", self.host.root, "setup", "local", "child", ("true",), 60,
            SourceIdentity("s"), request_id="child", parent_job_id=parent["job_id"]))[0]
        connection = self.host.repo.connection
        self.assertTrue(short_lane_eligible(connection, parent["job_id"]))
        self.assertFalse(short_lane_eligible(connection, child["job_id"]))
        self.assertFalse(short_lane_eligible(connection, other))

    def test_the_lane_is_bounded(self):
        self.saturate()
        first, second, third = self.short(), self.short(), self.short()
        self.assertIn(first, self.host.launched)
        self.assertIn(second, self.host.launched)
        self.assertNotIn(third, self.host.launched)
        self.assertEqual(self.host.scheduler.fast_lane()["short_lane_in_use"], 2)

    def test_the_lane_never_takes_a_fast_lane_slot(self):
        self.saturate()
        self.host.scheduler.short_lane_slots = 0
        step = self.short()
        self.assertNotIn(step, self.host.launched)
        self.assertEqual(self.host.scheduler.fast_lane()["fast_lane_in_use"], 0)


class ShortLaneOrderTests(ShortLaneCase):
    def fill_lane(self):
        self.saturate()
        running = [self.short(), self.short()]
        for job_id in running:
            self.assertIn(job_id, self.host.launched)
        return running

    def test_short_jobs_keep_their_order_inside_the_lane(self):
        running = self.fill_lane()
        older, younger = self.short(), self.short()
        self.host.free_without_drain(running[0])
        # Admission of the younger one must not take the lane slot the older
        # short job waits for, whichever path calls it.
        with self.assertRaises(WorkspaceBusy) as caught:
            self.host.scheduler.acquire(self.host.repo.get(younger))
        self.assertEqual(caught.exception.kind, "order")
        self.host.service.drain_queue()
        self.assertIn(older, self.host.launched)
        self.assertNotIn(younger, self.host.launched)

    def test_the_drain_skips_lane_jobs_while_the_lane_is_full(self):
        self.fill_lane()
        waiting = self.short()
        self.assertFalse(self.host.scheduler.lane_has_room(waiting))
        with mock.patch.object(self.host.service, "get", wraps=self.host.service.get) as get:
            self.host.service.drain_queue()
        self.assertNotIn(mock.call(waiting, reconcile=False), get.call_args_list)

    def test_the_drain_offers_a_freed_lane_slot_while_normal_slots_stay_full(self):
        running = self.fill_lane()
        waiting = self.short()
        self.assertNotIn(waiting, self.host.launched)
        self.host.service.cancel(running[0])  # frees a lane slot and drains
        self.assertIn(waiting, self.host.launched)


class QueueReasonTests(ShortLaneCase):
    def test_every_job_behind_a_full_host_says_capacity(self):
        # The xspeed-dev case: applies hold every slot and several jobs wait.
        # The ones behind the oldest wait for a slot too, not for their turn.
        _, waiting = self.saturate()
        later = [self.host.submit("apply-c"), self.host.submit("apply-d")]
        for job_id in (waiting, *later):
            self.assertEqual(self.host.state(job_id), ("queued", "capacity_busy"))

    def test_a_free_slot_behind_an_older_job_says_queue_order(self):
        _, waiting = self.saturate()
        younger = self.host.submit("apply-c")
        self.host.scheduler.max_parallel = 3  # two slots free, the older job not yet drained
        with self.assertRaises(WorkspaceBusy) as caught:
            self.host.scheduler.acquire(self.host.repo.get(younger))
        self.assertEqual((caught.exception.kind, caught.exception.queue_reason),
                         ("order", "queue_order"))

    def test_a_row_queued_before_the_split_still_counts_as_waiting(self):
        _, waiting = self.saturate()
        self.host.repo.connection.execute(
            "UPDATE jobs SET queue_reason=? WHERE job_id=?", (LEGACY_BUSY_REASON, waiting))
        self.host.repo.connection.commit()
        younger = self.host.submit("apply-c")
        row = self.host.repo.get(younger)
        self.assertEqual(older_candidate(self.host.repo.connection, row), waiting)


class ShortLaneConfigTests(unittest.TestCase):
    def test_the_environment_sets_the_count(self):
        self.assertEqual(short_lane_slots_from_env({}), 2)
        self.assertEqual(short_lane_slots_from_env({SHORT_LANE_SLOTS_ENV: "0"}), 0)
        self.assertEqual(short_lane_slots_from_env({SHORT_LANE_SLOTS_ENV: "4"}), 4)
        for bad in ("5", "-1", "two", "1.5"):
            with self.subTest(bad), self.assertRaises(JobSchedulerConfigError) as caught:
                short_lane_slots_from_env({SHORT_LANE_SLOTS_ENV: bad})
            self.assertEqual(caught.exception.code, "job_policy_invalid_short_lane_slots")

    def test_an_invalid_value_reserves_no_slot_and_says_why(self):
        with tempfile.TemporaryDirectory() as root:
            host = Host(root, slots=1)
            try:
                with mock.patch.dict("os.environ", {SHORT_LANE_SLOTS_ENV: "9"}):
                    host.submit("apply-a")
                    host.submit("apply-b")
                    step = host.service.submit(JobSubmission(
                        "exec", root, "setup", "local", "step", ("true",), 60,
                        SourceIdentity("s"), request_id="step"))["job_id"]
                    self.assertNotIn(step, host.launched)
                    view = host.scheduler.fast_lane()
                    self.assertEqual((view["short_lane_slots"], view["short_lane_error"]),
                                     (0, "job_policy_invalid_short_lane_slots"))
            finally:
                host.close()


if __name__ == "__main__":
    unittest.main()
