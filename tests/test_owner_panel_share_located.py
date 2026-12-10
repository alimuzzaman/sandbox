"""Owner-panel share list and revoke survive migrates, restarts and re-lays.

They find the stack's running gate by Compose labels and read no apply
evidence. A link whose gate was replaced is recorded revoked, never left
pending. Synthetic owner and Docker replies only; nothing reaches a daemon.
"""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.hosting import owner_panel_share as share
from sandbox.hosting import owner_share_store, target_lease
from sandbox.hosting.share import ShareRefusal
from tests import test_owner_panel_gate_recheck as base

gate = base.gate
PROJECT, ENV, SLUG = base.PROJECT, base.ENV, base.SLUG
GATE_ID, WP_ID = base.GATE_ID, base.WP_ID
NEW_GATE, NEW_WP = "e" * 64, "f" * 64
# A runtime source other than this checkout's: the gate was started by another version.
OTHER_SOURCE = "b3RoZXIgcnVudGltZQ=="
LINK = "l-" + "1" * 32


class LocatedShareTests(base.SettleTests):
    def setUp(self):
        super().setUp()
        resolved = str(gate.Path(self.owner.sandbox_home).resolve())
        self.owner = SimpleNamespace(sandbox_home=resolved, home=resolved, uid=1000)
        self.current_owner = self.owner
        self.with_manifest()
        self.calls = []
        for target in (patch.object(gate.subprocess, "Popen", side_effect=self.popen),
                       patch.object(share.time, "time", side_effect=lambda: self.clock[0]),
                       # Revoke rows carry their own target: the stack record is never read.
                       patch("sandbox.hosting.target_resolution._stack_record",
                             side_effect=lambda *a, **k: self.stack_record())):
            target.start()
            self.addCleanup(target.stop)
        self.record = {"slug": SLUG, "project": PROJECT, "environment": ENV}
        self.record_reads = 0

    def stack_record(self):
        self.record_reads += 1
        return dict(self.record)

    def popen(self, argv, **_):
        self.calls.append(argv)
        child = SimpleNamespace(pid=4243, returncode=0)
        if argv[4] == "php":
            reply = b""
        elif argv[9] == "list":
            reply = json.dumps({"ok": True, "links": [{"id": "l-" + "9" * 32}], "sessions": []}).encode()
        else:
            reply = json.dumps({"ok": True, "revoked_links": 1, "revoked_sessions": 2}).encode()
        child.communicate = lambda data=b"", timeout=None: (reply, b"")
        child.poll = lambda: 0
        return child

    def request_for(self, action, link_id=None):
        request = self.admitted(action)
        object.__setattr__(request, "link_id", link_id)
        return request

    def seed(self, *, wordpress=True, operation=None, phase="active", status="live"):
        later = int(self.clock[0]) + 600
        row = {"id": "a-" + "a" * 32, "remote": "fixture", "stack": SLUG, "phase": phase,
               "expires_at": later, "bindings": [share._binding(self.bind())],
               "grants": [{"id": LINK, "expires_at": later, "status": status,
                           "target": f"fixture/{PROJECT}/{ENV}", "wordpress": wordpress}],
               "operation": operation or {"id": "o-" + "0" * 32, "verb": "mint", "state": "completed"}}
        with owner_share_store.Store(self.owner.sandbox_home) as store:
            store.save(row)
        return row

    def stored(self, row_id="a-" + "a" * 32):
        # Read without the prune every open runs: a closed row would be gone.
        with patch.object(owner_share_store.Store, "prune"), \
                owner_share_store.Store(self.owner.sandbox_home) as store:
            rows = {row["id"]: row for row in store.rows("fixture", SLUG)}
        return rows.get(row_id)

    def lease(self, holder):
        path = gate.Path(target_lease.lease_path(self.owner.sandbox_home, PROJECT, ENV))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(f"{'f' * 32} {holder} {int(self.clock[0])}\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    def relay(self):
        """A re-lay: new gate and WordPress containers, a new runtime, new apply evidence."""
        self.docker.containers[base.GATE_ID[:12]][0] = NEW_GATE
        self.docker.containers[base.GATE_ID[:12]][5] = ["python3", "-c", gate.login._LOADER, OTHER_SOURCE]
        self.docker.containers[base.WP_ID[:12]][0] = NEW_WP
        self.summary["last_apply"] = {"status": "succeeded", "at": 2}
        self.summary["commit"] = "9" * 40

    def test_revoke_after_a_relay_records_the_link_revoked_and_removes_the_key(self):
        self.seed()
        self.relay()
        self.record = None  # nor does a missing stack record matter
        result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        item = self.stored()["grants"][0]
        self.assertEqual((item["status"], item.get("gate_replaced")), ("revoked", True))
        self.assertEqual(self.stored()["phase"], "revoked")
        # No exec into any gate: the replaced one is gone, the new one never held the link.
        self.assertEqual([argv[3] for argv in self.calls], [NEW_WP])
        self.assertEqual(self.calls[0][4], "php")
        self.assertEqual(self.record_reads, 0)

    def test_revoke_needs_no_apply_evidence_share_window_or_agent_mint(self):
        self.seed()
        self.summary["last_apply"] = {"status": "failed", "at": 3}
        self.summary["owner_share"]["validated"]["login_service"]["share"]["agent_mint"] = False
        with patch.object(gate.login, "assert_applicable", side_effect=ShareRefusal("x", "window ended")):
            result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        self.assertEqual((result["revoked_links"], result["revoked_keys"]), (1, 1))
        self.assertEqual([(argv[3], argv[4]) for argv in self.calls], [(GATE_ID, "python3"), (WP_ID, "php")])
        self.assertIn(LINK, self.calls[0])
        self.assertEqual(self.stored()["phase"], "revoked")

    def test_revoke_runs_the_gates_own_runtime_after_a_migrate(self):
        # A migrate changed this checkout's runtime, but the stack was not reapplied:
        # the gate's own code must read its links, or a live one would read as absent.
        self.seed(wordpress=False)
        self.docker.containers[base.GATE_ID[:12]][5] = ["python3", "-c", gate.login._LOADER, OTHER_SOURCE]
        result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls[0][3:8], [GATE_ID, "python3", "-c", gate._LOADER, OTHER_SOURCE])
        self.assertEqual(self.calls[0][8:], ["site", "revoke", "share", LINK])

    def test_a_gate_with_an_unknown_command_never_records_a_link_revoked(self):
        self.seed(wordpress=False)
        self.docker.containers[base.GATE_ID[:12]][5] = ["python3", "-c", "an older loader", OTHER_SOURCE]
        with self.assertRaises(ShareRefusal) as raised:
            share.execute(self.request_for("list"))
        self.assertEqual(raised.exception.code, "owner_share_upgrade_required")
        result = share.execute(self.request_for("revoke", LINK))
        self.assertEqual(result["code"], "share_cleanup_pending")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stored()["grants"][0]["status"], "live")

    def test_a_link_whose_gate_stopped_is_revoked_without_any_exec(self):
        self.seed(wordpress=False)
        self.docker.containers[base.GATE_ID[:12]][1] = False
        result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stored()["phase"], "revoked")

    def test_a_relay_seen_through_another_docker_daemon_proves_nothing(self):
        # The CLI now reaches another daemon: the original gate is "gone" there,
        # but that says nothing about the daemon the link was minted on.
        self.seed()
        self.relay()
        self.docker.daemon = "b2c3d4e5-0000-4000-8000-000000000002"
        result = share.execute(self.request_for("revoke", LINK))
        self.assertEqual(result["code"], "share_cleanup_pending")
        self.assertEqual([item.get("reason_code") for item in result["still_live"]],
                         ["docker_daemon_changed"])
        self.assertEqual(self.calls, [])
        item = self.stored()["grants"][0]
        self.assertEqual((item["status"], item.get("reason")), ("live", "docker_daemon_changed"))
        # Back on the daemon it was minted on, the same revoke settles it.
        self.docker.daemon = base.DAEMON_ID
        self.assertTrue(share.execute(self.request_for("revoke", LINK))["ok"])
        self.assertEqual(self.stored()["phase"], "revoked")
        self.assertNotIn("reason", self.stored()["grants"][0])

    def test_a_row_from_before_the_daemon_id_keeps_the_old_checks(self):
        row = self.seed(wordpress=False)
        del row["bindings"][0]["docker_daemon"]
        with owner_share_store.Store(self.owner.sandbox_home) as store:
            store.save(row)
        self.docker.containers[base.GATE_ID[:12]][1] = False
        self.docker.daemon = None  # never asked
        result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        self.assertEqual(self.stored()["phase"], "revoked")

    def test_a_stopped_gate_on_another_daemon_neither_lists_nor_revokes_a_session(self):
        # A copy of the stack's gate is stopped on the daemon the CLI reaches now;
        # the links and sessions were made on another one.
        self.seed()
        self.docker.containers[base.GATE_ID[:12]][1] = False
        self.docker.daemon = "b2c3d4e5-0000-4000-8000-000000000002"
        result = share.execute(self.request_for("list"))
        self.assertFalse(result["ok"])
        self.assertIn("docker_daemon_changed", result["partial_reasons"])
        with self.assertRaises(ShareRefusal) as raised:
            share.execute(self.request_for("revoke", "s-" + "2" * 32))
        self.assertEqual(raised.exception.code, "owner_share_gate_unavailable")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stored()["grants"][0]["status"], "live")

    def test_an_unreadable_daemon_id_settles_nothing(self):
        self.seed(wordpress=False)
        self.docker.containers[base.GATE_ID[:12]][1] = False
        self.docker.daemon = None
        # The refusal is reported as the row's pending cleanup, never as success.
        self.assertEqual(share.execute(self.request_for("revoke", LINK))["code"], "share_cleanup_pending")
        self.assertEqual(self.stored()["grants"][0]["status"], "live")
        self.assertEqual(self.calls, [])

    def test_a_pending_link_past_its_expiry_settles_whatever_daemon_the_cli_reaches(self):
        operation = {"id": "o-" + "1" * 32, "verb": "revoke", "pid": 4242, "state": "unknown",
                     "grant_id": LINK, "exited_at": self.clock[0] - gate.EFFECT_DRAIN_SECONDS}
        self.seed(operation=operation, phase="cleanup_pending")
        self.docker.daemon = None
        self.clock[0] += 601
        self.assertTrue(share.execute(self.request_for("revoke", LINK))["ok"])
        self.assertEqual(self.stored()["phase"], "revoked")

    def test_the_panel_projection_keeps_the_daemon_reason(self):
        from sandbox.commands import ui_dash
        grant = {"target": f"fixture/{PROJECT}/{ENV}", "entry": "share", "id": LINK,
                 "expires_at": 1, "status": "live"}
        for reason in ("docker_daemon_changed", "runtime_unavailable"):
            self.assertEqual(ui_dash._share_grants([{**grant, "reason_code": reason}])[0]["reason_code"],
                             reason)

    def test_create_records_the_daemon_it_minted_on(self):
        self.assertEqual(share._binding(self.bind())["docker_daemon"], base.DAEMON_ID)
        self.docker.daemon = "not a daemon id"
        with self.assertRaises(ShareRefusal) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "owner_share_gate_unavailable")

    def test_an_unknown_create_settles_after_a_relay_and_releases_its_lease(self):
        operation = {"id": "o-" + "1" * 32, "verb": "mint", "pid": 4242, "state": "unknown",
                     "grant_id": LINK, "exited_at": self.clock[0] - gate.EFFECT_DRAIN_SECONDS}
        self.seed(operation=operation, phase="cleanup_pending", status="unknown")
        lease = self.lease("a" * 32)
        self.relay()
        result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        self.assertFalse(lease.exists())
        self.assertEqual(self.stored()["grants"][0]["status"], "revoked")

    def test_list_after_a_relay_reads_the_new_gate_and_closes_replaced_links(self):
        self.seed(wordpress=False)
        self.relay()
        result = share.execute(self.request_for("list"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["links"], [{"id": "l-" + "9" * 32}])
        self.assertEqual([argv[3] for argv in self.calls], [NEW_GATE])
        self.assertEqual(self.calls[0][7], OTHER_SOURCE)
        self.assertEqual(self.stored()["phase"], "revoked")
        self.assertEqual(result["attempts"][0]["still_live"], [])

    def test_list_runs_while_an_apply_holds_the_target_lease(self):
        lease = self.lease("job" + "0" * 29)
        result = share.execute(self.request_for("list"))
        self.assertTrue(result["ok"])
        self.assertTrue(lease.exists())  # an apply's lease is never touched
        with owner_share_store.Store(self.owner.sandbox_home) as store:
            self.assertEqual(store.rows("fixture", SLUG), [])  # the observation is gone

    def test_list_without_a_running_gate_lists_nothing(self):
        self.docker.containers[base.GATE_ID[:12]][1] = False
        result = share.execute(self.request_for("list"))
        self.assertEqual((result["ok"], result["links"], result["sessions"]), (True, [], []))
        self.assertEqual(self.calls, [])

    def test_no_gate_container_at_all_proves_nothing(self):
        # Labels find no gate, running or stopped (another daemon, a renamed project):
        # the list is partial and a session revoke refuses instead of reporting success.
        self.docker.gone.add(GATE_ID)
        result = share.execute(self.request_for("list"))
        self.assertEqual((result["ok"], result["partial_reasons"]), (False, ["gate_unavailable"]))
        with self.assertRaises(ShareRefusal) as raised:
            share.execute(self.request_for("revoke", "s-" + "2" * 32))
        self.assertEqual(raised.exception.code, "owner_share_gate_unavailable")
        self.assertEqual(self.calls, [])

    def test_a_gone_original_gate_proves_nothing_when_no_gate_is_found(self):
        # Docker answers "No such object" for the original id and lists no gate at all:
        # the CLI may point at another daemon, so the live link stays live.
        self.seed(wordpress=False)
        self.docker.gone.add(GATE_ID)
        self.docker.containers[base.GATE_ID[:12]][0] = "9" * 64
        self.docker.gone.add("9" * 64)
        result = share.execute(self.request_for("revoke", LINK))
        self.assertEqual(result["code"], "share_cleanup_pending")
        self.assertEqual(self.stored()["grants"][0]["status"], "live")
        self.assertEqual(self.calls, [])

    def test_a_docker_failure_reading_the_gate_is_not_a_version_mismatch(self):
        self.docker.command_fails = True
        with self.assertRaises(ShareRefusal) as raised:
            share.execute(self.request_for("list"))
        self.assertEqual(raised.exception.code, "owner_share_gate_unavailable")

    def test_a_pending_link_past_its_expiry_settles_without_any_gate(self):
        # Prune keeps pending rows, so without this an unreadable gate blocks create for ever.
        operation = {"id": "o-" + "1" * 32, "verb": "revoke", "pid": 4242, "state": "unknown",
                     "grant_id": LINK, "exited_at": self.clock[0] - gate.EFFECT_DRAIN_SECONDS}
        self.seed(operation=operation, phase="cleanup_pending")
        self.docker.ps_fails = True
        self.clock[0] += 601
        result = share.execute(self.request_for("revoke", LINK))
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stored()["phase"], "revoked")

    def test_an_original_gate_docker_still_runs_is_never_recorded_revoked(self):
        # No gate under the stack's labels, yet Docker says the minted-into one runs.
        self.seed(wordpress=False)
        self.docker.containers[base.GATE_ID[:12]][1] = False
        self.docker.states[GATE_ID] = "true"
        result = share.execute(self.request_for("revoke", LINK))
        self.assertEqual(result["code"], "share_cleanup_pending")
        self.assertEqual(self.stored()["grants"][0]["status"], "live")
        self.assertEqual(self.calls, [])

    def test_a_pending_row_does_not_hide_the_gates_links(self):
        operation = {"id": "o-" + "1" * 32, "verb": "mint", "pid": 4242, "state": "unknown",
                     "grant_id": LINK, "boot_id": base.BOOT, "start": "111", "start_source": "proc"}
        self.seed(operation=operation, phase="cleanup_pending", status="unknown")
        with patch.object(gate._process, "process_absence_proven", return_value=False), \
                patch.object(gate._process, "capture_process_identity",
                             return_value=gate._process.ProcessIdentity(base.BOOT, 4242, "111", "")), \
                patch.object(gate, "_proc_start", return_value="111"):
            result = share.execute(self.request_for("list"))
        self.assertEqual((result["ok"], result["partial_reasons"]), (False, ["cleanup_pending"]))
        self.assertEqual(result["links"], [{"id": "l-" + "9" * 32}])

    def test_an_unreadable_docker_never_records_a_link_revoked(self):
        self.seed()
        self.docker.ps_fails = True
        result = share.execute(self.request_for("revoke", LINK))
        self.assertEqual(result["code"], "share_cleanup_pending")
        self.assertEqual(result["still_live"][0]["status"], "live")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stored()["grants"][0]["status"], "live")

    def test_a_live_original_keeps_the_row_pending(self):
        operation = {"id": "o-" + "1" * 32, "verb": "mint", "pid": 4242, "state": "unknown",
                     "grant_id": LINK, "boot_id": base.BOOT, "start": "111", "start_source": "proc"}
        self.seed(operation=operation, phase="cleanup_pending", status="unknown")
        lease = self.lease("a" * 32)
        with patch.object(gate._process, "process_absence_proven", return_value=False), \
                patch.object(gate._process, "capture_process_identity",
                             return_value=gate._process.ProcessIdentity(base.BOOT, 4242, "111", "")), \
                patch.object(gate, "_proc_start", return_value="111"):
            result = share.execute(self.request_for("revoke", LINK))
        self.assertEqual(result["code"], "share_cleanup_pending")
        self.assertTrue(lease.exists())
        self.assertEqual(self.calls, [])


def load_tests(loader, standard_tests, pattern):
    """Only this module's tests; the borrowed fixtures' own tests run in their module."""
    return unittest.TestSuite(LocatedShareTests(name) for name in sorted(vars(LocatedShareTests))
                              if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
