"""Read-only ``host stack`` forms run from any directory; mutating forms keep source."""
from __future__ import annotations

import unittest
from pathlib import Path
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


CONTROLLER_WRITES = (
    ("stack ttl", _args("stack", "ttl", confirm=True)),
    ("stack ttl (no confirm)", _args("stack", "ttl")),
    ("stack limits --per-owner --confirm", _args("stack", "limits", per_owner=3, confirm=True)),
)


class ControllerLifetimeWriteTests(unittest.TestCase):
    """Feedback 5194a10f, f84f3cd8: ttl staged the checkout and lost the owner."""

    def test_lifetime_writes_run_on_the_controller(self):
        for label, args in CONTROLLER_WRITES:
            with self.subTest(label), \
                    patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                    patch("sandbox.application.server_cli.dispatch_server_cli") as submit:
                self.assertTrue(dispatch.controller_lifetime_write(args))
                self.assertFalse(dispatch.dispatch_host_if_selected(args))
                submit.assert_not_called()

    def test_other_mutating_forms_are_not_controller_writes(self):
        for label, args in (("limits --per-owner", _args("stack", "limits", per_owner=3)),
                            ("reap --confirm", _args("stack", "reap", confirm=True)),
                            ("down --confirm", _args("stack", "down", confirm=True)),
                            ("up --confirm", _args("stack", "up", confirm=True)),
                            ("follow status", _args("follow", "status"))):
            with self.subTest(label):
                self.assertFalse(dispatch.controller_lifetime_write(args))

    def test_ttl_takes_the_owner_from_the_controller_checkout(self):
        store = Mock()
        store.list.return_value = {"records": [{"kind": "stack", "slug": "pr-1",
                                                "compose_project": "sandbox-host-p-pr-1"}]}
        store.call.return_value = {"record": {"lifetime": "temporary", "ttl_seconds": 86400}}
        args = _args("stack", "ttl", confirm=True, name="pr-1", ttl="1d", lifetime=None,
                     owner=None, force_owner=False)
        with patch.object(host_stack, "_entry", return_value={"host": "box"}), \
                patch.object(host_stack, "_store", return_value=store) as make_store, \
                patch.object(host_stack.naming, "_git", return_value="Owner Name"), \
                patch.object(host_stack.lifetime_client, "controller_owner",
                             side_effect=lambda label: {"label": label, "controller": "c"}), \
                patch.object(host_stack.stack_registry, "locked") as locked:
            locked.return_value.__enter__.return_value.get.return_value = None
            payload = host_stack._ttl(args)
        self.assertEqual(make_store.call_args.args[1]["label"], "Owner Name")
        store.call.assert_called_once_with("update", compose_project="sandbox-host-p-pr-1",
                                           force_owner=False, ttl_seconds=86400)
        self.assertEqual(payload["action"], "stack-ttl")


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
        for label, args in (("down --confirm", _args("stack", "down", confirm=True)),
                            ("reap --confirm", _args("stack", "reap", confirm=True))):
            with self.subTest(label), \
                    patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                    patch("sandbox.application.server_cli.server_cli_context_if_selected",
                          return_value=None), \
                    patch("sandbox.application.server_cli.dispatch_server_cli") as submit:
                with self.assertRaises(FileNotFoundError):
                    dispatch._dispatch_host_if_selected(args)
                submit.assert_not_called()


class FollowControlSourceTests(unittest.TestCase):
    """host follow reads no checkout: it stages the fixed one-file control source."""

    def test_follow_status_stages_the_control_source_from_any_directory(self):
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as runtime, tempfile.TemporaryDirectory() as cwd:
            args = _args("follow", "status", project_dir=None)
            previous = os.getcwd()
            os.chdir(cwd)
            try:
                with patch("sandbox.core._paths.RUNTIME_DIR", runtime), \
                        patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                        patch("sandbox.application.server_cli.server_cli_context_if_selected",
                              return_value=None), \
                        patch("sandbox.application.server_cli.dispatch_server_cli",
                              return_value={"ok": True, "job_id": "a" * 32}) as submit, \
                        patch("sys.stdout"):
                    self.assertTrue(dispatch._dispatch_host_if_selected(args))
                    first = submit.call_args.kwargs["project_dir"]
                    self.assertTrue(dispatch._dispatch_host_if_selected(
                        _args("follow", "run-now", project_dir=None, name="dev")))
                    second = submit.call_args.kwargs["project_dir"]
            finally:
                os.chdir(previous)
            self.assertEqual(first, second)
            self.assertEqual(Path(first).name, dispatch.CONTROL_SOURCE_DIR)
            self.assertEqual(Path(first).parent.parent, Path(runtime))
            tracked = subprocess.run(["git", "ls-files"], cwd=first, capture_output=True,
                                     text=True, check=True).stdout.split()
            self.assertEqual(tracked, ["README"])
            self.assertEqual(list(submit.call_args.args[1][:2]), ["host", "follow"])
            # run-now fits the server's reserved fast lane.
            self.assertEqual(submit.call_args.kwargs["timeout_seconds"], 120)

    def test_the_control_source_commit_is_the_same_everywhere(self):
        import tempfile
        commits = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as runtime, \
                    patch("sandbox.core._paths.RUNTIME_DIR", runtime):
                commits.append(dispatch._head_commit(dispatch.control_source_checkout()))
        self.assertIsNotNone(commits[0])
        self.assertEqual(commits[0], commits[1])

    def test_an_exported_git_dir_never_reaches_the_callers_repository(self):
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as runtime, tempfile.TemporaryDirectory() as caller:
            subprocess.run(["git", "init", "-q", caller], check=True)
            env = {"GIT_DIR": os.path.join(caller, ".git"), "GIT_WORK_TREE": caller,
                   "GIT_INDEX_FILE": os.path.join(caller, ".git", "index")}
            with patch("sandbox.core._paths.RUNTIME_DIR", runtime), patch.dict(os.environ, env):
                target = dispatch.control_source_checkout()
            self.assertTrue((target / ".git").is_dir())
            self.assertIsNotNone(dispatch._head_commit(target))
            log = subprocess.run(["git", "-C", caller, "rev-parse", "--verify", "-q", "HEAD"],
                                 capture_output=True, text=True)
            self.assertNotEqual(log.returncode, 0)  # the caller's repository got no commit
            self.assertFalse(Path(caller, ".git", "index").exists())

    def test_a_broken_leftover_control_source_is_replaced(self):
        import tempfile
        with tempfile.TemporaryDirectory() as runtime:
            leftover = Path(runtime) / "server-cli" / dispatch.CONTROL_SOURCE_DIR
            leftover.mkdir(parents=True)
            (leftover / "README").write_text("left by an older release")
            with patch("sandbox.core._paths.RUNTIME_DIR", runtime):
                target = dispatch.control_source_checkout()
            self.assertEqual(target, leftover)
            self.assertIsNotNone(dispatch._head_commit(target))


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
