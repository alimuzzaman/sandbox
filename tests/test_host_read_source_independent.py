"""Read-only ``host stack`` forms run from any directory; mutating forms keep source."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sandbox.commands import host_stack
from sandbox.hosting import server_cli_dispatch as dispatch

JOINED = {"joined": True, "control_transport": "tailscale"}
NOT_A_CHECKOUT = "/nonexistent/not-a-checkout"


def _args(action, sub=None, **fields):
    base = {"action": action, "image_action": sub, "stack_action": sub, "remote": "box",
            "project_dir": NOT_A_CHECKOUT, "template": None, "json": True, "request_id": None,
            "confirm": False, "plan": False, "here": False, "all": False,
            "per_owner": None, "total": None, "min_free_gb": None,
            "_server_cli_argv": ("host", action, *((sub,) if sub else ()), "--remote", "box", "--json")}
    base.update(fields)
    return SimpleNamespace(**base)


READ_ONLY = (
    ("stack list", _args("stack", "list")),
    ("status --all", _args("status", all=True)),
    ("stack limits (show)", _args("stack", "limits")),
    ("stack reap --plan", _args("stack", "reap", plan=True)),
)

MUTATING_OR_SOURCE = (
    ("stack limits --per-owner", _args("stack", "limits", per_owner=3)),
    ("stack limits --total", _args("stack", "limits", total=10)),
    ("stack limits --min-free-gb", _args("stack", "limits", min_free_gb=5.0)),
    ("stack limits --min-free-gb 0", _args("stack", "limits", min_free_gb=0.0)),
    ("stack limits --per-owner --confirm", _args("stack", "limits", per_owner=3, confirm=True)),
    ("stack limits --confirm", _args("stack", "limits", confirm=True)),
    ("stack reap --confirm", _args("stack", "reap", confirm=True)),
    ("stack reap --plan --confirm", _args("stack", "reap", plan=True, confirm=True)),
    ("stack reap (no mode)", _args("stack", "reap")),
    ("stack up", _args("stack", "up")),
    ("stack up --confirm", _args("stack", "up", confirm=True)),
    ("stack down --confirm", _args("stack", "down", confirm=True)),
    ("stack ttl", _args("stack", "ttl")),
    ("stack sweep", _args("stack", "sweep")),
    ("apply --confirm", _args("apply", confirm=True)),
    ("plan", _args("plan")),
    ("status", _args("status")),
    ("follow status", _args("follow", "status")),
    ("follow add", _args("follow", "add")),
)


class SourceIndependentPredicateTests(unittest.TestCase):
    def test_read_only_forms_are_source_independent(self):
        for label, args in READ_ONLY:
            with self.subTest(label):
                self.assertTrue(dispatch.source_independent_read(args))

    def test_mutating_and_source_reading_forms_are_not(self):
        for label, args in MUTATING_OR_SOURCE:
            with self.subTest(label):
                self.assertFalse(dispatch.source_independent_read(args))


class JoinedDispatchTests(unittest.TestCase):
    def test_read_only_forms_never_stage_source_or_submit(self):
        for label, args in READ_ONLY:
            with self.subTest(label), \
                    patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                    patch("sandbox.application.server_cli.dispatch_server_cli") as submit:
                self.assertFalse(dispatch.dispatch_host_if_selected(args))
                submit.assert_not_called()

    def test_mutating_stack_forms_still_reach_source_staging(self):
        # A non-existent --project-dir fails at the source-root resolution that
        # only a source-staging dispatch performs.
        for label, args in (("limits --per-owner --confirm",
                             _args("stack", "limits", per_owner=3, confirm=True)),
                            ("reap --confirm", _args("stack", "reap", confirm=True))):
            with self.subTest(label), \
                    patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                    patch("sandbox.application.server_cli.server_cli_context_if_selected",
                          return_value=None), \
                    patch("sandbox.application.server_cli.dispatch_server_cli") as submit:
                with self.assertRaises(FileNotFoundError):
                    dispatch._dispatch_host_if_selected(args)
                submit.assert_not_called()


class HandlerTests(unittest.TestCase):
    def test_limits_show_reads_policy_without_a_caller_or_checkout(self):
        store = Mock()
        store.call.return_value = {"policy": {"per_owner": 3, "total": 10, "min_free_bytes": 0}}
        with patch.object(host_stack, "_entry", return_value={"host": "box"}), \
                patch.object(host_stack, "_store", return_value=store) as make_store, \
                patch.object(host_stack, "_caller") as caller:
            payload = host_stack._limits(_args("stack", "limits"))
        self.assertEqual(payload["mode"], "show")
        make_store.assert_called_once_with({"host": "box"}, None)
        store.call.assert_called_once_with("policy")
        caller.assert_not_called()

    def test_reap_plan_runs_the_remote_plan_only(self):
        result = {"ok": True, "action": "stack-reap", "mode": "plan", "candidates": [], "outcomes": []}
        with patch.object(host_stack, "_entry", return_value={"host": "box"}), \
                patch("sandbox.hosting.lifetime.reaper.run_remote", return_value=result) as run, \
                patch("sandbox.hosting.tailnet_names.stack_mail.release") as release:
            payload = host_stack._reap(_args("stack", "reap", plan=True))
        run.assert_called_once_with({"host": "box"}, "box", confirm=False)
        release.assert_not_called()
        self.assertEqual(payload["mode"], "plan")


if __name__ == "__main__":
    unittest.main()
