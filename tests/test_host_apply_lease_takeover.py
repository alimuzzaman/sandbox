"""A server-owner apply records its target lease; a later one takes over a dead job's.

The lease files and their lock are real; the registry is synthetic. Without Linux
/proc the cessation scan is patched.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sandbox.application import server_cli_apply_lease as leases
from sandbox.application import server_cli_exec_recovery as recovery
from sandbox.hosting import target_lease
from sandbox.hosting.follow import tick as follow_tick

DEAD, TAKER = "1" * 32, "2" * 32
BOOT = "11111111-2222-3333-4444-555555555555"
OTHER_BOOT = "22222222-3333-4444-5555-666666666666"
NOW = datetime.now(timezone.utc)


def _iso(value):
    return value.isoformat().replace("+00:00", "Z")


def job(job_id=DEAD, *, lifecycle="failed", stopped=True, parent=None, kind="server-cli",
        boot=None, reason="exit_nonzero", code=1):
    ended = lifecycle in recovery.ENDED_LIFECYCLES | {"interrupted"}
    return {"job_id": job_id, "kind": kind, "target_kind": "local", "lifecycle": lifecycle,
            "termination_reason": reason if ended else None, "exit_code": code if ended else None, "started_at": _iso(NOW - timedelta(minutes=10)),
            "finished_at": _iso(NOW - timedelta(minutes=1)) if ended else None,
            "result_json": json.dumps({"owned_work_stopped": stopped, "stop_error": None,
                                       "owned_descendants": []}) if ended else None,
            "parent_job_id": parent,
            "process": {"host_boot_id": boot, "child_pid": 4242, "supervisor_pid": 4241, "child_pgid": 4242,
                        "supervisor_start_identity": "supervisor-start",
                        "child_start_identity": "child-start"}}


class _Connection:
    def __init__(self, registry):
        self.registry = registry

    def execute(self, sql, params):
        job_id, kind = params
        rows = [(json.dumps(payload),) for (owner, event, payload) in self.registry.events
                if owner == job_id and event == kind]
        return type("Rows", (), {"fetchall": lambda self: rows})()


class Registry:
    def __init__(self, *rows):
        # The job that takes a lease over is itself recorded and running.
        self.rows = {row["job_id"]: row for row in (job(TAKER, lifecycle="running"), *rows)}
        self.events = []
        self.connection = _Connection(self)

    def list(self, *, kind, limit, cursor_job_id=None):
        return [dict(row) for row in self.rows.values() if row["kind"] == kind][:limit]

    def children(self, job_id):
        return [dict(row) for row in self.rows.values() if row.get("parent_job_id") == job_id]

    def snapshot(self, job_id):
        return dict(self.rows[job_id])

    def append_event(self, job_id, kind, payload):
        self.events.append((job_id, kind, payload))
        return len(self.events)

    def close(self):
        pass


class TakeOverEndedApplyLeaseTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (home / ".sandbox").mkdir(mode=0o700)
        self.path = Path(target_lease.lease_path(str(home), "project", "dev"))
        descriptor = os.open(str(self.path) + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(descriptor)
        self.home = str(home)
        self.boot = self.enterContext(patch("sandbox.jobs.process._boot_id", return_value=BOOT))
        self.ceased = self.enterContext(patch.object(recovery, "_ceased", return_value={}))
        self.taker = leases.apply_lease_owner(TAKER)

    def hold(self, holder=None, *, since=None, token=None):
        holder = holder or leases.apply_lease_owner(DEAD)
        token = token or secrets.token_hex(16)
        since = int((NOW - timedelta(minutes=5)).timestamp()) if since is None else since
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(descriptor, f"{token} {holder} {since}\n".encode())
        os.close(descriptor)
        return token, self.path.read_text()

    def recorded(self, registry, token, *, job_id=DEAD, target="project/dev", path=None):
        registry.events.append((job_id, leases.ACQUIRED, {
            "holder": leases.apply_lease_owner(job_id), "token": token,
            "path": str(path or self.path), "target": target}))

    def take(self, registry):
        return leases.take_over_ended_apply_lease(self.path, owner=self.taker, target="project/dev",
                                                  job_id=TAKER, repository=registry)

    def assert_refused(self, registry, body):
        self.assertIsNone(self.take(registry))
        self.assertEqual(self.path.read_text(), body)

    def test_the_recorded_lease_of_an_ended_stopped_apply_is_taken_over(self):
        token, _ = self.hold()
        registry = Registry(job())
        self.recorded(registry, token)
        lease, previous = self.take(registry)
        self.assertEqual(previous, DEAD)
        self.assertEqual(self.path.read_text().split()[:2], [lease["token"], self.taker])
        self.assertEqual(registry.events[-1][:2], (DEAD, leases.TAKEN_OVER))
        self.assertEqual(registry.events[-1][2]["by_job_id"], TAKER)

    def test_a_withheld_apply_that_ended_stopped_no_longer_holds_the_target(self):
        # An effect-unknown apply skips its own release; its recorded lease is taken.
        token, _ = self.hold()
        registry = Registry(job(lifecycle="failed"))
        self.recorded(registry, token)
        self.assertEqual(self.take(registry)[1], DEAD)

    def test_an_unrecorded_lease_is_refused(self):
        # The ocp-trial case: the holder hash matched only by timing.
        _, body = self.hold()
        self.assert_refused(Registry(job()), body)

    def test_a_record_for_another_token_path_or_target_is_refused(self):
        token, body = self.hold()
        for change in ({"token": secrets.token_hex(16)}, {"path": "/elsewhere.lease"},
                       {"target": "project/prod"}):
            with self.subTest(change=change):
                registry = Registry(job())
                self.recorded(registry, change.get("token", token), path=change.get("path"),
                              target=change.get("target", "project/dev"))
                self.assert_refused(registry, body)

    def test_a_lease_whose_token_was_released_is_refused(self):
        token, body = self.hold()
        registry = Registry(job())
        self.recorded(registry, token)
        registry.events.append((DEAD, leases.RELEASED, {"token": token}))
        self.assert_refused(registry, body)

    def test_a_running_interrupted_or_unstopped_job_is_refused(self):
        token, body = self.hold()
        for row in (job(lifecycle="running"), job(lifecycle="interrupted"), job(stopped=False),
                    job(stopped=None)):
            with self.subTest(lifecycle=row["lifecycle"], result=row["result_json"]):
                registry = Registry(row)
                self.recorded(registry, token)
                self.assert_refused(registry, body)

    def test_a_live_process_or_unfinished_child_is_refused(self):
        token, body = self.hold()
        registry = Registry(job())
        self.recorded(registry, token)
        self.ceased.side_effect = ValueError("original_exec_recovery_unavailable")
        self.assert_refused(registry, body)
        self.ceased.side_effect = None
        registry = Registry(job(), job("3" * 32, lifecycle="running", parent=DEAD))
        self.recorded(registry, token)
        self.assert_refused(registry, body)

    def test_a_host_restart_proves_even_an_interrupted_holder_ended(self):
        # Its supervisor died with the host, so it never wrote a stop proof.
        token, _ = self.hold()
        registry = Registry(job(lifecycle="interrupted", stopped=False, boot=BOOT))
        self.recorded(registry, token)
        self.boot.return_value = OTHER_BOOT
        self.assertEqual(self.take(registry)[1], DEAD)

    def test_an_unreadable_or_unrecorded_boot_identity_is_not_a_restart(self):
        token, body = self.hold()
        for current, recorded in ((None, BOOT), (OTHER_BOOT, None), (OTHER_BOOT, "legacy-host-name")):
            with self.subTest(current=current, recorded=recorded):
                registry = Registry(job(lifecycle="interrupted", stopped=False, boot=recorded))
                self.recorded(registry, token)
                self.boot.return_value = current
                self.assert_refused(registry, body)

    def follow_busy(self, registry):
        """What the stack follow's busy check says about the target."""
        with patch.object(leases, "_repository", return_value=registry):
            return follow_tick.target_busy({"project": "project", "environment": "dev"}, home=self.home)[0]

    def test_the_follow_is_not_held_up_by_a_lease_the_next_apply_takes_over(self):
        # The real case: an apply withheld its rollback, failed and kept its
        # lease. The follow called the target busy and never started the apply
        # that would have taken the lease over.
        token, body = self.hold()
        registry = Registry(job())
        self.recorded(registry, token)
        events = list(registry.events)
        self.assertIsNone(self.follow_busy(registry))
        self.assertEqual((self.path.read_text(), registry.events), (body, events), "the check changes nothing")
        self.assertEqual(self.take(registry)[1], DEAD)

    def test_only_a_person_takes_over_from_an_apply_stopped_from_outside(self):
        # Docker keeps a container whose client was killed, and only a person
        # checks `docker ps`. The follow's own apply is refused under the lease
        # lock too: the holder can change after the follow's last check.
        for lifecycle, reason, code in (("timed_out", "deadline_exceeded", 124),
                                        ("cancelled", "cancelled_by_request", 130),
                                        ("failed", "output_storage_failed", None),
                                        ("failed", "process_killed", -9), ("failed", "exit_nonzero", -15),
                                        ("failed", "exit_nonzero", 143), ("failed", "exit_nonzero", None)):
            with self.subTest(reason=reason, code=code):
                token, body = self.hold()
                registry = Registry(job(lifecycle=lifecycle, reason=reason, code=code))
                self.recorded(registry, token)
                self.assertEqual(self.follow_busy(registry), "target_lease_held")
                self.started_by(registry, "follow", "apply")
                self.assert_refused(registry, body)
                self.started_by(registry, "stack", "up")
                self.assertEqual(self.take(registry)[1], DEAD)

    def test_the_follows_own_apply_takes_over_from_one_that_failed_by_itself_or_before_a_restart(self):
        for row, boot in ((job(), BOOT), (job(lifecycle="timed_out", reason="deadline_exceeded", boot=BOOT), OTHER_BOOT)):
            with self.subTest(lifecycle=row["lifecycle"]):
                self.boot.return_value = boot
                token, _ = self.hold()
                registry = Registry(row)
                self.recorded(registry, token)
                self.started_by(registry, "follow", "apply")
                self.assertIsNone(self.follow_busy(registry))
                self.assertEqual(self.take(registry)[1], DEAD)

    def started_by(self, registry, *command):
        parent = "4" * 32
        registry.rows[parent] = dict(job(parent, lifecycle="running"),
                                     command_json=json.dumps(["/sb", "host", *command, "--name", "dev"]))
        registry.rows[TAKER] = job(TAKER, lifecycle="running", parent=parent)

    def test_the_follow_stays_busy_wherever_the_takeover_would_refuse(self):
        token, body = self.hold()
        for name, rows in (("running", [job(lifecycle="running")]),
                           ("interrupted", [job(lifecycle="interrupted", boot=BOOT)]),
                           ("stop unproven", [job(stopped=False)]),
                           ("live child job", [job(), job("3" * 32, lifecycle="running", parent=DEAD)])):
            with self.subTest(holder=name):
                registry = Registry(*rows)
                self.recorded(registry, token)
                self.assertEqual(self.follow_busy(registry), "target_lease_held")
                self.assert_refused(registry, body)
        with self.subTest(holder="unrecorded"):
            self.assertEqual(self.follow_busy(Registry(job())), "target_lease_held")
        registry = Registry(job())
        self.recorded(registry, token)
        with self.subTest(holder="live process"):
            self.ceased.side_effect = ValueError("original_exec_recovery_unavailable")
            self.assertEqual(self.follow_busy(registry), "target_lease_held")
            self.ceased.side_effect = None
        with self.subTest(holder="lease lock held by an operation"), recovery._lease_lock(self.path):
            self.assertEqual(self.follow_busy(registry), "target_lease_held")
        with self.subTest(holder="no registry"), \
                patch.object(leases, "_repository", side_effect=OSError("unreadable")):
            self.assertEqual(follow_tick.target_busy({"project": "project", "environment": "dev"},
                                                     home=self.home)[0], "target_lease_held")

    def test_an_unfinished_grandchild_is_refused(self):
        token, body = self.hold()
        registry = Registry(job(), job("3" * 32, parent=DEAD),
                            job("5" * 32, lifecycle="running", parent="3" * 32))
        self.recorded(registry, token)
        self.assert_refused(registry, body)

    def test_a_record_of_the_same_path_spelled_differently_is_matched(self):
        token, _ = self.hold()
        registry = Registry(job())
        self.recorded(registry, token, path=str(self.path.parent) + "//./" + self.path.name)
        self.assertEqual(self.take(registry)[1], DEAD)

    def test_the_new_holder_is_recorded_before_the_lease_is_written(self):
        token, body = self.hold()
        registry = Registry(job())
        self.recorded(registry, token)
        with patch.object(recovery, "_write_lease", side_effect=OSError("disk full")):
            with self.assertRaises(target_lease.LeaseUnavailable):
                self.take(registry)
        self.assertEqual(self.path.read_text(), body)
        acquired = [payload for job_id, kind, payload in registry.events
                    if job_id == TAKER and kind == leases.ACQUIRED]
        self.assertEqual(len(acquired), 1)
        self.assertEqual(acquired[0]["holder"], self.taker)
        lease, _ = self.take(registry)
        self.assertTrue(lease["recorded"])
        self.assertIn({"holder": self.taker, "token": lease["token"], "path": str(self.path),
                       "target": "project/dev"},
                      [payload for job_id, kind, payload in registry.events
                       if job_id == TAKER and kind == leases.ACQUIRED])

    def test_a_nested_apply_whose_parent_still_runs_is_taken_over(self):
        # A stack-up follower keeps running; only the nested apply holds the lease.
        token, _ = self.hold()
        registry = Registry(job(parent="4" * 32), job("4" * 32, lifecycle="running"))
        self.recorded(registry, token)
        self.assertEqual(self.take(registry)[1], DEAD)

    def test_a_lease_taken_outside_the_jobs_run_is_refused(self):
        token, body = self.hold(since=int((NOW + timedelta(minutes=5)).timestamp()))
        registry = Registry(job())
        self.recorded(registry, token)
        self.assert_refused(registry, body)

    def test_an_exec_or_controller_holder_is_never_taken_by_this_rule(self):
        for holder in (recovery.exec_lease_owner(DEAD), secrets.token_hex(16)):
            with self.subTest(holder=holder):
                token, body = self.hold(holder)
                registry = Registry(job())
                self.recorded(registry, token)
                self.assert_refused(registry, body)
        self.ceased.assert_not_called()


class AcquireAndReleaseRecordTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry()
        self.enterContext(patch.object(leases, "_repository", return_value=self.registry))
        self.entry = type("Entry", (), {"require_current": lambda self: type("C", (), {"job_id": DEAD})()})()

    def run_lease(self, code=0):
        def run(command):
            return subprocess.CompletedProcess(command, code, "", "")
        return run

    def test_acquisition_and_confirmed_release_are_recorded_in_the_job(self):
        lease = leases.acquire_owner_lease(self.entry, "/h/.sandbox/x.lease", "project", "dev", self.run_lease())
        self.assertEqual(lease["owner"], leases.apply_lease_owner(DEAD))
        leases.release_owner_lease(lease, self.run_lease())
        kinds = [(job_id, kind, payload["token"], payload["target"]) for job_id, kind, payload in self.registry.events]
        self.assertEqual(kinds, [(DEAD, leases.ACQUIRED, lease["token"], "project/dev"),
                                 (DEAD, leases.RELEASED, lease["token"], "project/dev")])

    def test_a_failed_release_is_not_recorded(self):
        lease = leases.acquire_owner_lease(self.entry, "/h/.sandbox/x.lease", "project", "dev", self.run_lease())
        leases.release_owner_lease(lease, self.run_lease(code=1))
        self.assertEqual([kind for _, kind, _ in self.registry.events], [leases.ACQUIRED])

    def test_a_taken_over_lease_is_recorded_once(self):
        lease = {"path": "/h/.sandbox/x.lease", "token": "t" * 32,
                 "owner": leases.apply_lease_owner(DEAD), "recorded": True}
        with patch.object(leases, "take_over_ended_apply_lease", return_value=(lease, None)):
            taken = leases.acquire_owner_lease(self.entry, "/h/.sandbox/x.lease", "project", "dev",
                                               self.run_lease(code=target_lease.HELD_EXIT))
        self.assertNotIn("recorded", taken)
        self.assertEqual(self.registry.events, [])

    def test_a_held_lease_without_proof_still_refuses(self):
        with patch.object(leases, "take_over_ended_apply_lease", return_value=None):
            with self.assertRaises(target_lease.LeaseHeld):
                leases.acquire_owner_lease(self.entry, "/h/.sandbox/x.lease", "project", "dev",
                                           self.run_lease(code=target_lease.HELD_EXIT))
        self.assertEqual(self.registry.events, [])

    def test_a_held_lease_owned_by_panel_row_names_the_operation(self):
        from sandbox.hosting import owner_share_store
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        holder = "a" * 32
        row_id = "a-" + holder
        with owner_share_store.Store(str(home)) as store:
            store.save({
                "id": row_id,
                "remote": "fixture",
                "stack": "example",
                "phase": "cleanup_pending",
                "kind": "wordpress-admin",
                "grants": [],
                "bindings": [{"snapshot": {"project": "project", "environment": "dev"}}],
            })
        lease_path = Path(target_lease.lease_path(str(home), "project", "dev"))
        lease_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lease_path.write_text(f"{'b' * 32} {holder} 123\n", encoding="utf-8")
        lease_path.chmod(0o600)
        with patch.object(leases, "take_over_ended_apply_lease", return_value=None):
            with self.assertRaises(target_lease.LeaseHeld) as raised:
                leases.acquire_owner_lease(self.entry, str(lease_path), "project", "dev",
                                           self.run_lease(code=target_lease.HELD_EXIT))
        self.assertIn(f"owner-panel operation {row_id}", str(raised.exception))
        self.assertIn("kind=wordpress-admin", str(raised.exception))
        self.assertIn("phase=cleanup_pending", str(raised.exception))
        self.assertIn("stack=example", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
