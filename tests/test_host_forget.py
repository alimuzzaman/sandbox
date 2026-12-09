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


class HostForgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="sb-host-forget-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        from sandbox.hosting.recovery.repository import RecoveryRepository
        self.repository = RecoveryRepository(self.root / "hosts.json", self.root / "locks")
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch("sandbox.hosting.recovery.repository.RecoveryRepository",
                                       lambda: self.repository))
        stack.enter_context(mock.patch.object(destroy.hosting, "load_host_state",
                                              lambda: LOAD_STATE(self.root / "hosts.json")))
        # Nothing here may reach a server or a provider.
        for name in ("ssh_run", "resolve_sandbox_home"):
            stack.enter_context(mock.patch.object(destroy.remote, name, side_effect=AssertionError(name)))
        stack.enter_context(mock.patch.object(destroy.cloudflare, "Client", side_effect=AssertionError("cloudflare")))
        stack.enter_context(mock.patch.object(destroy, "_target_lease", side_effect=AssertionError("lease")))

    def write(self, **hosts):
        self.repository._write({"version": 1, "hosts": hosts,
                                destroy.DNS_CLEANUP_FIELD: {"gone/site/prod": [ROW]},
                                "coverage_release_pending": {"gone/site/prod": ["example.test"]}})

    def state(self):
        return LOAD_STATE(self.root / "hosts.json")

    def test_refuses_while_the_remote_is_registered(self):
        self.write(**{"live/site/prod": {"compose_project": "sandbox-host-site-prod", "records": []}})
        with self.assertRaises(destroy.ForgetError) as refused:
            destroy.forget("live", "site", "prod", registered=True, confirm=True)
        self.assertEqual(refused.exception.code, "remote_still_registered")
        self.assertIn("live/site/prod", self.state()["hosts"])

    def test_dry_run_reports_and_changes_nothing(self):
        self.write(**{"gone/site/prod": {"compose_project": "sandbox-host-site-prod", "records": [ROW]}})
        before = (self.root / "hosts.json").read_bytes()
        result = destroy.forget("gone", "site", "prod", registered=False)
        self.assertEqual(result["state"], "found")
        self.assertEqual(result["dns_records"][0]["name"], "site.example.test")
        self.assertEqual(result["dns_records"][0]["content"], "192.0.2.10")
        self.assertFalse(result["dns_records"][0]["shared_with_other_target"])
        self.assertEqual((self.root / "hosts.json").read_bytes(), before)
        self.assertIn("would forget", destroy.render_forget(result, confirmed=False))

    def test_rows_saved_before_snapshots_report_their_previous_value(self):
        old = {"zone_id": "z1", "created_id": "rec-2",
               "previous": {"id": "rec-0", "name": "old.example.test", "type": "CNAME", "content": "origin.example.test"}}
        self.write(**{"gone/site/prod": {"compose_project": "sandbox-host-site-prod", "records": [old]}})
        row = destroy.forget("gone", "site", "prod", registered=False)["dns_records"][0]
        self.assertEqual((row["name"], row["type"], row["content"], row["previous_content"]),
                         ("old.example.test", "CNAME", None, "origin.example.test"))
        self.assertEqual(row["record_id"], "rec-2")
        text = destroy.render_forget(destroy.forget("gone", "site", "prod", registered=False), confirmed=False)
        self.assertIn("CNAME old.example.test -> unrecorded, last saved origin.example.test", text)

    def test_confirm_drops_only_that_target_and_its_markers(self):
        keep = {"compose_project": "sandbox-host-other-prod", "records": [ROW]}
        self.write(**{"gone/site/prod": {"compose_project": "sandbox-host-site-prod", "records": [ROW]},
                      "live/other/prod": keep})
        result = destroy.forget("gone", "site", "prod", registered=False, confirm=True)
        self.assertEqual(result["state"], "forgotten")
        self.assertTrue(result["dns_records"][0]["shared_with_other_target"])
        state = self.state()
        self.assertNotIn("gone/site/prod", state["hosts"])
        self.assertEqual(state["hosts"]["live/other/prod"], keep)
        self.assertNotIn(destroy.DNS_CLEANUP_FIELD, state)
        self.assertNotIn("gone/site/prod", state.get("coverage_release_pending", {}))
        again = destroy.forget("gone", "site", "prod", registered=False, confirm=True)
        self.assertEqual(again["state"], "absent")

    def test_cli_checks_registration_locally_and_prints_json(self):
        from sandbox.commands import hosting as host_cmd
        self.write(**{"gone/site/prod": {"compose_project": "sandbox-host-site-prod", "records": [ROW]}})
        args = argparse.Namespace(action="forget", remote="gone", target="site/prod",
                                  confirm=True, json=True)
        output = io.StringIO()
        with mock.patch.object(host_cmd.remote, "get_remote", return_value=None) as lookup, \
                contextlib.redirect_stdout(output):
            host_cmd._cmd_host_forget(args)
        lookup.assert_called_once_with("gone", adopt_joined=False)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"], "forgotten")
        self.assertNotIn("gone/site/prod", self.state()["hosts"])


if __name__ == "__main__":
    unittest.main()
