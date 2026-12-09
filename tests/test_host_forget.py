"""`sb host forget`: drop a dead server's target from local state, contacting nothing."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import sandbox.core._hosting as hosting
from sandbox.hosting import destroy

LOAD_STATE = hosting.load_host_state
ROW = {"zone_id": "z1", "created_id": "rec-1",
       "applied": {"id": "rec-1", "name": "site.example.test", "type": "A", "content": "192.0.2.10"}}
OTHER = {"zone_id": "z1", "created_id": "rec-2",
         "applied": {"id": "rec-2", "name": "b.example.test", "type": "A", "content": "192.0.2.11"}}


def entry(*records):
    return {"compose_project": "sandbox-host-site-prod", "records": list(records)}


class HostForgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="sb-host-forget-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        from sandbox.hosting.recovery.repository import RecoveryRepository
        self.repository = RecoveryRepository(self.root / "hosts.json", self.root / "locks")
        self.registered = {}
        self.registration_locks = []

        def lookup(name, adopt_joined=True):
            self.assertFalse(adopt_joined, "forget must never join-adopt over the network")
            return self.registered.get(name)

        @contextlib.contextmanager
        def registration_lock(name=None, *, timeout_seconds=30):
            self.registration_locks.append(name)
            yield

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch("sandbox.hosting.recovery.repository.RecoveryRepository",
                                       lambda: self.repository))
        stack.enter_context(mock.patch.object(destroy.hosting, "load_host_state",
                                              lambda: LOAD_STATE(self.root / "hosts.json")))
        stack.enter_context(mock.patch.object(destroy.remote, "get_remote", lookup))
        stack.enter_context(mock.patch.object(destroy.remote, "registered_remote_lock", registration_lock))
        # Nothing here may reach a server or a provider.
        for name in ("ssh_run", "resolve_sandbox_home"):
            stack.enter_context(mock.patch.object(destroy.remote, name, side_effect=AssertionError(name)))
        stack.enter_context(mock.patch.object(destroy.cloudflare, "Client", side_effect=AssertionError("cloudflare")))
        stack.enter_context(mock.patch.object(destroy, "_target_lease", side_effect=AssertionError("lease")))

    def write(self, markers=True, **hosts):
        state = {"version": 1, "hosts": hosts}
        if markers:
            state[destroy.DNS_CLEANUP_FIELD] = {"gone/site/prod": [OTHER]}
            state["coverage_release_pending"] = {"gone/site/prod": ["example.test"]}
        self.repository._write(state)

    def state(self):
        return LOAD_STATE(self.root / "hosts.json")

    def test_refuses_while_the_remote_is_registered(self):
        self.registered["live"] = {"ssh": "x"}
        self.write(**{"live/site/prod": entry()})
        with self.assertRaises(destroy.ForgetError) as refused:
            destroy.forget("live", "site", "prod", confirm=True)
        self.assertEqual(refused.exception.code, "remote_still_registered")
        self.assertEqual(self.registration_locks, ["live"])
        self.assertIn("live/site/prod", self.state()["hosts"])

    def test_dry_run_reports_everything_and_changes_nothing(self):
        self.write(**{"gone/site/prod": entry(ROW)})
        before = (self.root / "hosts.json").read_bytes()
        result = destroy.forget("gone", "site", "prod")
        self.assertEqual(result["state"], "found")
        self.assertEqual(result["dns_records"][0]["name"], "site.example.test")
        self.assertEqual(result["dns_records"][0]["content"], "192.0.2.10")
        self.assertFalse(result["dns_records"][0]["shared_with_other_target"])
        self.assertEqual(result["dns_cleanup_pending"][0]["name"], "b.example.test")
        self.assertEqual(result["coverage_release_pending"], ["example.test"])
        self.assertEqual((self.root / "hosts.json").read_bytes(), before)
        text = destroy.render_forget(result, confirmed=False)
        self.assertIn("would forget", text)
        self.assertIn("dns cleanup pending A b.example.test", text)
        self.assertIn("shared coverage release pending in zone example.test", text)
        self.assertIn("re-run with --confirm", text)

    def test_rows_saved_before_snapshots_report_their_last_saved_value(self):
        old = {"zone_id": "z1", "created_id": "rec-2",
               "previous": {"id": "rec-0", "name": "old.example.test", "type": "CNAME",
                            "content": "origin.example.test"}}
        self.write(markers=False, **{"gone/site/prod": entry(old)})
        result = destroy.forget("gone", "site", "prod")
        row = result["dns_records"][0]
        self.assertEqual((row["name"], row["type"], row["content"], row["previous_content"]),
                         ("old.example.test", "CNAME", None, "origin.example.test"))
        self.assertEqual(row["record_id"], "rec-2")
        self.assertIn("CNAME old.example.test -> unrecorded, last saved origin.example.test",
                      destroy.render_forget(result, confirmed=False))

    def test_confirm_drops_only_that_target_and_its_markers(self):
        keep = {"compose_project": "sandbox-host-other-prod", "records": [ROW]}
        self.write(**{"gone/site/prod": entry(ROW), "live/other/prod": keep})
        result = destroy.forget("gone", "site", "prod", confirm=True)
        self.assertEqual(result["state"], "forgotten")
        self.assertTrue(result["dns_records"][0]["shared_with_other_target"])
        state = self.state()
        self.assertNotIn("gone/site/prod", state["hosts"])
        self.assertEqual(state["hosts"]["live/other/prod"], keep)
        self.assertNotIn(destroy.DNS_CLEANUP_FIELD, state)
        self.assertNotIn("coverage_release_pending", state)
        self.assertEqual(destroy.forget("gone", "site", "prod", confirm=True)["state"], "absent")

    def test_a_real_namesake_is_kept_and_a_fence_placeholder_goes(self):
        self.write(markers=False, **{"gone/site/blue-sandbox": entry(ROW),
                                     "gone/site-blue/sandbox": entry(OTHER)})
        result = destroy.forget("gone", "site", "blue-sandbox", confirm=True)
        self.assertEqual(result["keys"], ["gone/site/blue-sandbox"])
        self.assertEqual(list(self.state()["hosts"]), ["gone/site-blue/sandbox"])

        fence = {"compose_project": "sandbox-host-site-blue-sandbox",
                 "active_operation": {"action": "destroy", "started_at": 1}}
        self.write(markers=False, **{"gone/site/blue-sandbox": entry(ROW), "gone/site-blue/sandbox": fence})
        result = destroy.forget("gone", "site", "blue-sandbox", confirm=True)
        self.assertEqual(sorted(result["keys"]), ["gone/site-blue/sandbox", "gone/site/blue-sandbox"])
        self.assertEqual(self.state()["hosts"], {})

    def test_markers_without_an_entry_are_shown_and_cleared(self):
        self.write()
        dry = destroy.forget("gone", "site", "prod")
        self.assertEqual(dry["state"], "markers_only")
        text = destroy.render_forget(dry, confirmed=False)
        self.assertIn("no state entry; would forget its cleanup markers", text)
        self.assertIn("re-run with --confirm", text)
        done = destroy.forget("gone", "site", "prod", confirm=True)
        self.assertEqual(done["state"], "markers_cleared")
        self.assertNotIn(destroy.DNS_CLEANUP_FIELD, self.state())
        self.assertNotIn("coverage_release_pending", self.state())

    def test_stack_records_are_listed_then_forgotten_after_the_write(self):
        self.write(markers=False, **{"gone/site/prod": entry()})
        calls = []

        def stacks(confirm):
            calls.append((confirm, "gone/site/prod" in self.state()["hosts"]))
            return [{"slug": "site-prod", "status": "removed" if confirm else "would_remove"}]

        dry = destroy.forget("gone", "site", "prod", stacks=stacks)
        self.assertEqual(dry["stacks"][0]["status"], "would_remove")
        self.assertIn("stack record site-prod: would_remove", destroy.render_forget(dry, confirmed=False))
        done = destroy.forget("gone", "site", "prod", confirm=True, stacks=stacks)
        self.assertEqual(done["stacks"][0]["status"], "removed")
        self.assertTrue(done["complete"])
        self.assertEqual(calls, [(False, True), (True, False)])

    def test_locks_follow_the_apply_order_and_stacks_run_outside_the_state_lock(self):
        self.write(markers=False, **{"gone/site/blue-sandbox": entry()})
        order = []
        port, state_lock = self.repository.target_mutation_port, self.repository.state_lock

        def target_port(*args, **kwargs):
            real = port(*args, **kwargs)
            return mock.Mock(target_mutation_transaction=lambda key: order.append(("target", key))
                             or real.target_mutation_transaction(key))

        def stacks(confirm):
            order.append(("stacks", confirm))
            with state_lock(timeout_seconds=0.2):  # free again: forget released it
                pass
            return []

        with mock.patch.object(self.repository, "target_mutation_port", target_port), \
                mock.patch.object(self.repository, "state_lock",
                                  lambda **kw: order.append(("state",)) or state_lock(**kw)), \
                mock.patch.object(destroy.remote, "get_remote",
                                  lambda name, adopt_joined=True: order.append(("registration",)) and None):
            destroy.forget("gone", "site", "blue-sandbox", confirm=True, stacks=stacks)
        self.assertEqual(order, [("target", "gone/site-blue/sandbox"), ("target", "gone/site/blue-sandbox"),
                                 ("registration",), ("state",), ("stacks", True)])

    def test_a_busy_target_lock_changes_nothing(self):
        self.write(**{"gone/site/prod": entry(ROW)})
        before = (self.root / "hosts.json").read_bytes()
        holder = self.repository.target_mutation_port("destroy", timeout_seconds=1)
        with holder.target_mutation_transaction("gone/site/prod"), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(destroy.ForgetError) as busy:
            destroy.forget("gone", "site", "prod", confirm=True, lock_wait=0.3)
        self.assertEqual(busy.exception.code, "operation_busy")
        self.assertIn("host forget: waiting", err.getvalue())
        self.assertEqual((self.root / "hosts.json").read_bytes(), before)
        self.assertEqual(self.registration_locks, [])

    def test_a_busy_registration_lock_changes_nothing(self):
        self.write(**{"gone/site/prod": entry(ROW)})
        before = (self.root / "hosts.json").read_bytes()
        with mock.patch.object(destroy.remote, "registered_remote_lock",
                               side_effect=TimeoutError("remote_registration_busy")), \
                self.assertRaises(destroy.ForgetError) as busy:
            destroy.forget("gone", "site", "prod", confirm=True)
        self.assertEqual(busy.exception.code, "operation_busy")
        self.assertEqual((self.root / "hosts.json").read_bytes(), before)

    def test_only_a_placeholder_is_still_dropped(self):
        fence = {"compose_project": "sandbox-host-site-blue-sandbox",
                 "active_operation": {"action": "destroy", "started_at": 1}}
        self.write(markers=False, **{"gone/site-blue/sandbox": fence})
        result = destroy.forget("gone", "site", "blue-sandbox", confirm=True)
        self.assertEqual(result["keys"], ["gone/site-blue/sandbox"])
        self.assertEqual(self.state()["hosts"], {})

    def test_only_stack_records_are_forgotten_and_a_kept_one_is_incomplete(self):
        self.write(markers=False)
        result = destroy.forget("gone", "site", "prod", confirm=True,
                                stacks=lambda confirm: [{"slug": "site-prod", "status": "kept",
                                                         "reason": "TimeoutError"}])
        self.assertEqual(result["state"], "absent")
        self.assertFalse(result["complete"])
        text = destroy.render_forget(result, confirmed=True)
        self.assertIn("no state entry; only stack records", text)
        self.assertIn("re-run the same command to finish", text)

    def test_cli_prints_json_and_forgets_stack_records(self):
        from sandbox.commands import hosting as host_cmd
        from sandbox.commands import host_stack
        self.write(markers=False, **{"gone/site/prod": entry(ROW)})
        args = argparse.Namespace(action="forget", remote="gone", target="site/prod", confirm=True, json=True)
        output = io.StringIO()
        with mock.patch.object(host_stack, "forget_unreachable_target_stacks",
                               side_effect=lambda r, p, e, confirm: [
                                   {"slug": "site-prod", "status": "removed" if confirm else "would_remove"}],
                               ) as stacks, contextlib.redirect_stdout(output):
            host_cmd._cmd_host_forget(args)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"], "forgotten")
        self.assertEqual(payload["stacks"], [{"slug": "site-prod", "status": "removed"}])
        self.assertEqual([c.args for c in stacks.call_args_list], [("gone", "site", "prod", True)])
        self.assertNotIn("gone/site/prod", self.state()["hosts"])

    def test_cli_exits_1_when_a_stack_record_is_kept(self):
        from sandbox.commands import hosting as host_cmd
        from sandbox.commands import host_stack
        self.write(markers=False, **{"gone/site/prod": entry()})
        args = argparse.Namespace(action="forget", remote="gone", target="site/prod", confirm=True, json=True)
        output = io.StringIO()
        with mock.patch.object(host_stack, "forget_unreachable_target_stacks",
                               return_value=[{"slug": "site-prod", "status": "kept", "reason": "OSError"}]), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exited:
            host_cmd._cmd_host_forget(args)
        self.assertEqual(exited.exception.code, 1)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["ok"], payload["complete"], payload["state"]), (False, False, "forgotten"))

    def test_cli_lock_timeout_keeps_the_json_envelope(self):
        from sandbox.commands import hosting as host_cmd
        args = argparse.Namespace(action="forget", remote="gone", target="site/prod", confirm=True, json=True)
        output = io.StringIO()
        with mock.patch.object(destroy.remote, "registered_remote_lock",
                               side_effect=TimeoutError("remote_registration_busy")), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
            host_cmd._cmd_host_forget(args)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["ok"], payload["code"]), (False, "operation_busy"))


class StackRecordForgetTests(unittest.TestCase):
    def test_only_this_remotes_records_for_the_target(self):
        from sandbox.commands import host_stack
        registry = mock.MagicMock()
        registry.data = {}
        records = [{"slug": "a", "remote": "gone", "project": "site", "environment": "prod"},
                   {"slug": "b", "remote": "gone", "project": "site", "environment": "dev"}]
        with mock.patch.object(host_stack.stack_registry, "locked",
                               return_value=contextlib.nullcontext(registry)), \
                mock.patch.object(host_stack.stack_registry, "records_for_remote",
                                  return_value=records) as listed, \
                mock.patch.object(host_stack, "forget_stack") as forget_stack:
            self.assertEqual(host_stack.forget_unreachable_target_stacks("gone", "site", "prod", False),
                             [{"slug": "a", "status": "would_remove"}])
            forget_stack.assert_not_called()
            self.assertEqual(host_stack.forget_unreachable_target_stacks("gone", "site", "prod", True),
                             [{"slug": "a", "status": "removed"}])
        forget_stack.assert_called_once_with(registry, records[0], guarded=True)
        self.assertEqual({c.args[1] for c in listed.call_args_list}, {"gone"})

    def test_any_failure_is_kept_and_reported(self):
        from sandbox.commands import host_stack
        registry = mock.MagicMock()
        record = {"slug": "a", "remote": "gone", "project": "site", "environment": "prod"}
        with mock.patch.object(host_stack.stack_registry, "locked",
                               return_value=contextlib.nullcontext(registry)), \
                mock.patch.object(host_stack.stack_registry, "records_for_remote", return_value=[record]), \
                mock.patch.object(host_stack, "forget_stack", side_effect=KeyError("slug")):
            self.assertEqual(host_stack.forget_unreachable_target_stacks("gone", "site", "prod", True),
                             [{"slug": "a", "status": "kept", "reason": "KeyError"}])


if __name__ == "__main__":
    unittest.main()
