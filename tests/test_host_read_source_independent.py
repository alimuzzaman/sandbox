"""Read-only ``host stack`` forms run from any directory; mutating forms keep source."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sandbox.commands import host_stack
from sandbox.hosting import server_cli_dispatch as dispatch
from tests.subprocess_support import run_test_process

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
        for label, args in (("down --confirm", _args("stack", "down", name="dev", confirm=True)),
                            ("reap --confirm", _args("stack", "reap", confirm=True))):
            with self.subTest(label), \
                    patch("sandbox.core._remote.get_remote", return_value=JOINED), \
                    patch("sandbox.application.server_cli.server_cli_context_if_selected",
                          return_value=None), \
                    patch("sandbox.application.server_cli.dispatch_server_cli") as submit:
                with self.assertRaises(FileNotFoundError):
                    dispatch._dispatch_host_if_selected(args)
                submit.assert_not_called()


class FollowStatusReadTests(unittest.TestCase):
    """`host follow status --remote` is one read on the server; no source, no job."""

    OWNER = {"target_identity": "a" * 24, "ownership_marker": "marker-1"}
    PINNED = {**JOINED, "control_identity": {"schema_version": 1, "target_identity": "a" * 24},
              "mcp_service": {"ownership_marker": "marker-1"}}
    ANSWER = {"ok": True, "action": "follow-status", "follows": [], "timer": {}}

    def dispatch(self, reply, *, name=None, json_output=True, error=None, code=0, stderr="", entry=None):
        calls, out = [], []

        def ssh_run(entry, command, **_kwargs):
            calls.append(command)
            if error:
                raise error
            return SimpleNamespace(returncode=code, stderr=stderr,
                                   stdout=reply if isinstance(reply, str) else json.dumps(reply))
        args = _args("follow", "status", project_dir=None, name=name, json=json_output)
        with patch("sandbox.core._remote.get_remote", return_value=entry or self.PINNED), \
                patch("sandbox.core._remote.ssh_run", ssh_run), \
                patch.object(dispatch, "control_source_checkout", return_value=Path(__file__).parent), \
                patch("sandbox.application.server_cli_source_repair.dispatch_if_selected", return_value=False), \
                patch("sandbox.application.server_cli.server_cli_context_if_selected", return_value=None), \
                patch("sandbox.application.server_cli.dispatch_server_cli",
                      return_value={"ok": True, "job_id": "b" * 32}) as submit, \
                patch("builtins.print", side_effect=lambda text="", **_kw: out.append(text)):
            try:
                handled = dispatch.dispatch_host_if_selected(args)
            except SystemExit as exc:
                handled = f"exit {exc.code}"
        return handled, calls, out, submit

    def test_the_answer_is_printed_and_nothing_is_submitted(self):
        handled, calls, out, submit = self.dispatch(
            "a warning\n" + json.dumps({**self.ANSWER, **self.OWNER}) + "\n", name="dev")
        self.assertIs(handled, True)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith(
            "/sb-src/sb\" host follow status-direct --here --json --name dev"), calls)
        self.assertEqual(json.loads(out[0]), self.ANSWER)
        submit.assert_not_called()
        self.assertEqual(self.dispatch({**self.ANSWER, **self.OWNER}, json_output=False)[2],
                         ["no follows on this remote"])

    def test_another_owner_is_an_error_and_its_follows_are_not_shown(self):
        follows = {**self.ANSWER, "follows": [{"name": "private-follow"}]}
        refused = {"ok": False, "code": "follow_not_found", "error": "private-follow"}
        for label, reply in (
                ("machine", {**follows, **self.OWNER, "target_identity": "c" * 24}),
                ("marker", {**follows, **self.OWNER, "ownership_marker": "marker-2"}),
                ("no identity", follows), ("half", {**follows, "ownership_marker": "marker-1"}),
                ("refusal", {**refused, **self.OWNER, "ownership_marker": "marker-2"})):
            with self.subTest(label):
                handled, _, out, submit = self.dispatch(reply)
                self.assertEqual((handled, json.loads(out[0])["code"]), ("exit 1", "follow_owner_mismatch"))
                self.assertNotIn("private-follow", "".join(out))
                submit.assert_not_called()
        # A registration without a marker proves nothing either.
        unmarked = {**self.PINNED, "mcp_service": {}}
        self.assertEqual(self.dispatch({**follows, **self.OWNER}, entry=unmarked)[0], "exit 1")

    def test_a_registration_without_a_pinned_identity_reads_the_authenticated_one(self):
        entry = {key: value for key, value in self.PINNED.items() if key != "control_identity"}
        for identity, handled in (("a" * 24, True), ("c" * 24, "exit 1")):
            with patch("sandbox.resources.context.authenticated_target_identity",
                       return_value={"target_identity": identity}) as read:
                self.assertEqual(self.dispatch({**self.ANSWER, **self.OWNER}, entry=entry)[0], handled)
                read.assert_called_once_with("box")

    def test_only_a_server_that_does_not_know_the_read_gets_the_job(self):
        handled, _, out, submit = self.dispatch(
            "", code=2, stderr="usage: sandbox host\nsandbox host: error: argument image_action: "
                                "invalid choice: 'status-direct' (choose from 'status', 'add')\n")
        self.assertIs(handled, True)
        submit.assert_called_once()
        self.assertEqual(json.loads(out[0])["job_id"], "b" * 32)

    def test_every_other_failure_is_shown_and_never_replaced_by_a_job(self):
        unreadable = {"ok": False, "code": "host_here_result_unreadable", "error": "read it", "job_id": "d" * 32,
                      "acceptance": "accepted"}
        for label, reply, options, code in (
                ("job result", unreadable, {"code": 1}, "host_here_result_unreadable"),
                ("follow refusal", {"ok": False, "code": "follow_not_found", "error": "x", **self.OWNER},
                 {"code": 1}, "follow_not_found"),
                ("no owner record", {"ok": False, "code": "host_here_origin_unavailable", "error": "x"},
                 {"code": 1}, "host_here_origin_unavailable"),
                ("no output", "", {}, "follow_status_unavailable"),
                ("traceback", "", {"code": 1, "stderr": "ValueError: invalid choice: 'status-direct'"},
                 "follow_status_unavailable"),
                ("another argument", "", {"code": 2, "stderr": "error: argument action: invalid choice: 'follow'"},
                 "follow_status_unavailable"),
                ("not found", "", {"code": 127, "stderr": "sb: not found"}, "follow_status_unavailable"),
                ("unreachable", "", {"error": OSError("no route")}, "server_cli_execution_unavailable")):
            with self.subTest(label):
                handled, _, out, submit = self.dispatch(reply, **options)
                self.assertEqual((handled, json.loads(out[0])["code"]), ("exit 1", code))
                submit.assert_not_called()
        self.assertEqual(json.loads(self.dispatch(unreadable, code=1)[2][0]), unreadable)
        with patch("sandbox.commands.host_follow.die", side_effect=SystemExit(1)) as die:
            self.dispatch(unreadable, code=1, json_output=False)
        self.assertEqual(die.call_args.args[0], f"host_here_result_unreadable: read it (job {'d' * 32})")


class FollowControlSourceTests(unittest.TestCase):
    """host follow reads no checkout: it stages the fixed one-file control source."""

    def test_follow_command_stages_the_control_source_from_any_directory(self):
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as runtime, tempfile.TemporaryDirectory() as cwd:
            args = _args("follow", "pause", project_dir=None, name="dev")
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


class OutsideACheckoutTests(unittest.TestCase):
    """Feedback d3899aec: commands the server answers itself ran only in a Git checkout."""

    NEEDS_NO_SOURCE = (
        ("tailnet-name list", _args("tailnet-name", "list", server_held=True)),
        ("tailnet-name add", _args("tailnet-name", "add", server_held=True)),
        ("tailnet-name renew", _args("tailnet-name", "renew", server_held=True)),
        ("tailnet-name remove", _args("tailnet-name", "remove", server_held=True)),
        ("destroy", _args("destroy", target="p/e", confirm=True)),
        ("stack down --confirm", _args("stack", "down", name="dev", confirm=True)),
        ("stack sweep", _args("stack", "sweep")),
        ("stack reap --confirm", _args("stack", "reap", confirm=True)),
        *((f"{action} {flag}", _args(action, **{flag: value}))
          for action in ("status", "diagnose", "plan", "refresh-front-door")
          for flag, value in (("name", "dev"), ("target", "p/e"))),
        *((f"retire-delivery {flag}", _args("retire-delivery", original_request_id="r", confirm=True, **{flag: value}))
          for flag, value in (("name", "dev"), ("target", "p/e"))),
    )
    NEEDS_SOURCE = (
        ("apply --confirm", _args("apply", confirm=True)),
        ("recover", _args("recover", project_dir=".", environment="dev")),
        ("stack up", _args("stack", "up", template="t.yml", project_dir=".", plan=True)),
        ("plan", _args("plan")),
        ("status --environment", _args("status", environment="dev")),
        ("stack sweep --checkout", _args("stack", "sweep", checkout=["."])),
        ("destroy --project-dir", _args("destroy", target="p/e", project_dir=".")),
    )

    def setUp(self):
        import tempfile
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runtime = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(contextlib.chdir(self.folder))
        for target, value in (("sandbox.core._remote.get_remote", JOINED),
                              ("sandbox.application.server_cli.server_cli_context_if_selected", None),
                              ("sandbox.application.server_cli_source_repair.dispatch_if_selected", False)):
            self.enterContext(patch(target, return_value=value))
        self.enterContext(patch("sandbox.core._paths.RUNTIME_DIR", self.runtime))
        self.down_owner = self.enterContext(
            patch("sandbox.commands.host_stack.dispatched_down_owner", return_value=[]))
        self.submit = self.enterContext(patch("sandbox.application.server_cli.dispatch_server_cli",
                                              return_value={"ok": True, "job_id": "a" * 32}))

    def source_of(self, args):
        """The folder the job was given, as the caller's transport sees it."""
        self.submit.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(dispatch._dispatch_host_if_selected(SimpleNamespace(**vars(args))))
        self.without_source = self.submit.call_args.kwargs.get("without_source", False)
        return Path(self.submit.call_args.kwargs["project_dir"])

    def _outside(self, args):
        if args.project_dir == NOT_A_CHECKOUT:
            args.project_dir = None
        return args

    def test_commands_that_need_no_source_are_sent_without_one(self):
        for label, args in self.NEEDS_NO_SOURCE:
            with self.subTest(label):
                self.source_of(self._outside(args))
                self.assertTrue(self.without_source)
        self.assertEqual(self.down_owner.call_args.args[2], self.folder)

    def test_named_reads_skip_git_and_the_caller_manifest(self):
        for argv in (["init", "-q"], ["commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "x"]):
            run_test_process(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *argv],
                             env={"HOME": self.runtime}, check=True, capture_output=True)
        for action in ("status", "diagnose"):
            with self.subTest(action=action), patch.object(dispatch, "_manifest_here") as manifest, \
                    patch.object(dispatch.subprocess, "run") as git:
                self.assertEqual(self.source_of(_args(action, name="dev", project_dir=None)), self.folder)
                self.assertTrue(self.without_source)
                git.assert_not_called()
                manifest.assert_not_called()

    def test_commands_that_read_the_project_are_never_sent_without_it(self):
        for label, args in self.NEEDS_SOURCE:
            with self.subTest(label):
                self.assertFalse(dispatch.source_optional(self._outside(args)))
        (self.folder / "sandbox.hosting.yml").write_text("project: p\nenvironments: {e: {}}\n")
        # This manifest declares the requested target, so the job needs this folder.
        self.assertFalse(dispatch.source_optional(self._outside(_args("status", target="p/e"))))
        self.assertEqual(self.source_of(self._outside(_args("status", target="p/e"))), self.folder)
        self.assertFalse(self.without_source)
        self.assertEqual(self.source_of(_args("status", name="dev", project_dir=".")), self.folder)
        self.assertFalse(self.without_source)

    def test_unrelated_manifests_do_not_trigger_uploads(self):
        manifest = self.folder / "sandbox.hosting.yml"
        for content in ("project: other\nenvironments: {e: {}}", "project: p\nenvironments: {other: {}}",
                        "version: 1", "project: ["):
            manifest.write_text(content)
            for action in ("status", "diagnose"):
                with self.subTest(content=content, action=action):
                    self.source_of(_args(action, target="p/e", project_dir=None))
                    self.assertTrue(self.without_source)
                    self.assertFalse(dispatch.source_optional(_args(action, target="p/e", project_dir=".")))

    def test_checkout_based_diagnose_keeps_its_existing_route(self):
        (self.folder / "sandbox.hosting.yml").write_text("project: p\nenvironments: {e: {}}\n")
        for selectors in ({"target": "p/e", "project_dir": None}, {"name": "dev", "project_dir": "."},
                          {"environment": "dev", "project_dir": None}):
            with self.subTest(selectors=selectors):
                self.assertFalse(dispatch._dispatch_host_if_selected(_args("diagnose", **selectors)))
        self.submit.assert_not_called()

    def test_a_bare_status_lists_everything_on_the_remote(self):
        args = self._outside(_args("status"))
        with contextlib.redirect_stderr(io.StringIO()) as notice:
            self.assertFalse(dispatch.dispatch_host_if_selected(args))
        self.assertTrue(args.all)
        self.assertIn("listing everything recorded on box", notice.getvalue())
        self.submit.assert_not_called()
        (self.folder / "sandbox.hosting.yml").write_text("version: 1\n")
        self.assertFalse(dispatch.status_lists_everything(self._outside(_args("status"))))

    def test_the_servers_job_never_turns_a_status_into_the_full_listing(self):
        # A gitignored sandbox.hosting.yml is in the caller's checkout but not in
        # the job's copy. The job must fail on it, not answer another question.
        args = self._outside(_args("status"))
        with patch.dict("os.environ", {"SANDBOX_DURABLE_EXECUTION_KIND": "server-cli"}):
            self.assertFalse(dispatch.status_lists_everything(args))
            dispatch.dispatch_host_if_selected(args)
        self.assertFalse(args.all)

    def list_names(self, answer, *, status="succeeded", as_json=False):
        args = _args("tailnet-name", "list", server_held=True, project_dir=None, json=as_json,
                     _server_cli_argv=("host", "tailnet-name", "list", "--server-held", "--remote", "box"))
        owner = Mock()
        owner.read_output.return_value = {"data": answer, "encoding": "utf-8"}

        def wait(accepted, _observer, **_kwargs):
            accepted.update(ok=status == "succeeded", status=status)
        out, err, code = io.StringIO(), io.StringIO(), 0
        with patch("sandbox.hosting.host_wait._observer", return_value=(None, owner)), \
                patch("sandbox.application.job_wait.wait_for_receipt", side_effect=wait), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dispatch.dispatch_host_if_selected(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_the_server_held_list_prints_the_names(self):
        answer = json.dumps({"ok": True, "operation": "list", "remote": "box",
                             "names": [{"fqdn": "mail-dev.example.test", "upstream": "127.0.0.1:18158"}]})
        code, out, _ = self.list_names(answer)
        self.assertEqual(code, 0)
        self.assertIn("mail-dev.example.test  -> 127.0.0.1:18158", out)
        self.assertNotIn("a" * 32, out)
        self.assertIn("--json", self.submit.call_args.args[1])
        code, out, _ = self.list_names(answer, as_json=True)
        self.assertEqual((code, json.loads(out)["names"][0]["fqdn"]), (0, "mail-dev.example.test"))

    def ask(self, action, pages, *, status="succeeded", as_json=False, target=None, **fields):
        """An owner read whose job printed ``pages``."""
        selector = ("--target", target) if target else ("--name", "dev")
        argv = ("host", action, *selector, "--remote", "box", *(("--json",) if as_json else ()))
        args = _args(action, project_dir=None, name=None if target else "dev", target=target,
                     json=as_json, _server_cli_argv=argv, **fields)
        self.reads = []

        def read(_remote, _job, *, stream, encoding, **position):
            self.reads.append((stream, position))
            number = int(position.get("cursor", 0))
            return {"data": base64.b64encode(pages[number]).decode(), "encoding": encoding,
                    "has_more": number + 1 < len(pages), "cursor": str(number + 1)}

        def wait(accepted, _observer, **options):
            self.budget = options["budget_seconds"]
            accepted.update(ok=status == "succeeded", status=status)
        out, code = io.StringIO(), 0
        with patch("sandbox.hosting.host_wait._observer",
                   return_value=(None, SimpleNamespace(read_output=read))), \
                patch("sandbox.application.job_wait.wait_for_receipt", side_effect=wait), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                dispatch.dispatch_host_if_selected(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_status_plan_and_diagnose_of_a_stack_print_the_answer(self):
        text = "hub-dev / sandbox (box)\n  health: ready \u2713\n"
        for action in ("status", "plan", "diagnose"):
            for wait in (False, True):
                with self.subTest(action, wait=wait):
                    # A page may end inside a character.
                    raw = text.encode()
                    self.assertEqual(self.ask(action, [raw[:-3], raw[-3:]], wait=wait), (0, text))
                    self.assertLessEqual(self.budget, 480)
                    self.assertEqual({stream for stream, _ in self.reads}, {"stdout"})
                    self.assertNotIn("--json", self.submit.call_args.args[1])

    def test_a_long_json_answer_is_one_whole_document(self):
        answer = {"ok": True, "records": ["x" * 1000] * 150}
        raw = ("notice\n" + json.dumps(answer) + "\n").encode()
        code, out = self.ask("plan", [raw[:65536], raw[65536:131072], raw[131072:]], as_json=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {**answer, "job_id": "a" * 32})

    def test_targeted_status_relays_the_owner_answer_from_an_unrelated_checkout(self):
        (self.folder / "sandbox.hosting.yml").write_text("project: other\nenvironments: {e: {}}\n")
        answer = {"ok": True, "project": "p", "environment": "e"}
        code, out = self.ask("status", [json.dumps(answer).encode()], target="p/e", as_json=True)
        self.assertEqual((code, json.loads(out)), (0, {**answer, "job_id": "a" * 32}))
        self.assertTrue(self.submit.call_args.kwargs["without_source"])
        self.assertEqual(self.ask("status", [b"p/e is ready\n"], target="p/e"), (0, "p/e is ready\n"))

    def test_targeted_status_in_the_targets_own_checkout_prints_the_status(self):
        (self.folder / "sandbox.hosting.yml").write_text("project: p\nenvironments: {e: {}}\n")
        answer = {"ok": True, "project": "p", "environment": "e", "staged_revision": None}
        code, out = self.ask("status", [json.dumps(answer).encode()], target="p/e", as_json=True)
        self.assertEqual((code, json.loads(out)), (0, {**answer, "job_id": "a" * 32}))
        self.assertFalse(self.submit.call_args.kwargs.get("without_source"))

    def test_a_missing_failed_or_late_answer_is_never_a_success(self):
        refused = json.dumps({"ok": False, "code": "host_target_unknown", "error": "no stack"}).encode()
        for label, pages, status, code, field in (
                ("refused", [refused], "failed", 1, ("code", "host_target_unknown")),
                ("still running", [b""], "pending", 75, ("status", "pending")),
                ("no answer", [b""], "succeeded", 1, ("error_code", "host_result_unavailable"))):
            with self.subTest(label):
                got, out = self.ask("status", pages, status=status, as_json=True)
                payload = json.loads(out)
                self.assertEqual((got, payload["ok"], payload[field[0]], payload["job_id"]),
                                 (code, False, field[1], "a" * 32))
                self.assertEqual(self.ask("status", pages, status=status)[0], code)

    def test_failed_named_read_relays_the_refusal_to_text_callers(self):
        refused = {"ok": False, "code": "host_target_unknown", "error": "check sb host stack list"}
        code, out = self.ask("diagnose", [json.dumps(refused).encode()], status="failed")
        self.assertEqual(code, 1)
        self.assertIn("host_target_unknown", out)
        self.assertIn("check sb host stack list", out)

    def test_a_sweep_without_an_owner_shows_the_name_but_does_not_send_it(self):
        for name, owner, shown in (("Ann O'Neil", None, "--owner 'Ann O'\"'\"'Neil'"),
                                   ("", None, "pass --owner NAME"), ("Ann", "Bob", None)):
            with self.subTest(name=name, owner=owner), \
                    patch.object(host_stack.naming, "_git", return_value=name), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                dispatch.dispatch_host_if_selected(self._outside(_args("stack", "sweep", owner=owner)))
                json.loads(out.getvalue())
                self.assertFalse([word for word in self.submit.call_args.args[1] if "--owner" in word])
                if shown:
                    self.assertIn(shown, err.getvalue())
                else:
                    self.assertNotIn("--owner", err.getvalue())

    def test_a_sweep_job_without_an_owner_asks_for_one(self):
        unknown = host_stack.naming.HostingRefusal(host_stack.naming.OWNER_UNKNOWN, "set git config user.name")
        args = _args("stack", "sweep", checkout=[], owner=None)
        for in_job, text in ((True, "with --owner NAME"), (False, "set git config")):
            with self.subTest(in_job=in_job), patch.object(host_stack, "_entry", return_value={}), \
                    patch.object(host_stack, "_caller", side_effect=unknown), \
                    patch("sandbox.hosting.stack_registry.read", return_value={}), \
                    patch("sandbox.hosting.stack_registry.records_for_remote", return_value=[]), \
                    patch.object(host_stack, "_in_server_job", return_value=in_job), \
                    self.assertRaises((host_stack.StackCommandError, host_stack.naming.HostingRefusal)) as caught:
                host_stack._sweep(args)
            self.assertEqual(caught.exception.code, "stack_owner_unknown")
            self.assertIn(text, str(caught.exception))

    def test_a_list_without_an_answer_never_looks_empty(self):
        refused = json.dumps({"ok": False, "operation": "list", "code": "remote_unknown", "error": "gone"})
        for label, answer, status, expected in (
                ("still running", "", "pending", 75), ("unreadable", "", "succeeded", 1),
                ("refused", refused, "failed", 1)):
            with self.subTest(label):
                code, out, err = self.list_names(answer, status=status)
                self.assertEqual(code, expected)
                self.assertNotIn("no tailnet names", out + err)
        self.assertIn("remote_unknown: gone", err)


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
