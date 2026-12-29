"""CLI regression coverage for remote-first target selection."""

from pathlib import Path

import json
import hashlib
import subprocess
import unittest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands.runtime import cmd_exec, configure_exec_parser
from sandbox.runtimes.base import OperationResult


class RemoteFirstCliTests(unittest.TestCase):
    def setUp(self):
        # Transport fixtures represent projects with a primary descriptor.
        declared = patch("sandbox.config.descriptors.primary_config", return_value=Path("sandbox.config.json"))
        declared.start()
        self.addCleanup(declared.stop)
        # Descriptor staging and instance ownership have their own tests in
        # tests/test_wordpress_exec.py; these fixtures have no real project.
        for fixture in (
            patch("sandbox.commands.runtime._remote_descriptor_refusal", return_value=None, create=True),
            patch("sandbox.application.context.managed_native_project_selected", return_value=False),
            patch("sandbox.commands.runtime._wordpress_exec_selected", return_value=False, create=True),
            patch("sandbox.config.descriptors.discover_project_kind", return_value="compose"),
            patch("sandbox.commands.runtime._local_exec_owner", create=True,
                  side_effect=lambda args, root: {
                      "instance": getattr(args, "instance", None) or "wp-default", "root": root,
                      "label": getattr(args, "label", None) or "default"}),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_undeclared_directory_refuses_before_remote_submission(self):
        target = SimpleNamespace(kind="remote", project_root="/plain", remote_name="vps",
                                 sources={"identity": "project:plain"}, workspace_label="default", runtime_policy={})
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.config.descriptors.primary_config", return_value=None), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport") as transport, \
             patch("sys.stderr", StringIO()) as errors, self.assertRaises(SystemExit):
            cmd_exec(None, self._args(remote="vps", detach=True))
        transport.assert_not_called()
        self.assertIn("sb job-start", errors.getvalue())

    def test_local_detached_exec_submits_instance_controller_not_user_argv(self):
        submissions = []
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 sources={"identity": "project:local"}, workspace_label="default", runtime_policy={})
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target),
                        "job_service": SimpleNamespace(submit=lambda request: submissions.append(request) or
                                                       {"job_id": "a" * 32})}
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sys.stdout", StringIO()):
            cmd_exec(None, self._args(local=True, detach=True, instance="wp-unit", label="qa"))
        argv = submissions[0].argv
        self.assertEqual(argv[-3:], ("--", "npm", "test"))
        self.assertEqual(argv[1:4], ("exec", "--local", "--in-instance"))
        self.assertIn("/project", argv)
        self.assertEqual(argv[argv.index("--instance") + 1], "wp-unit")
        self.assertEqual(argv[argv.index("--label") + 1], "qa")

    def _args(self, **overrides):
        values = {
            "command": ["--", "npm", "test"], "local": False, "remote": None,
            "workspace": None, "timeout": None, "detach": False,
            "output_profile": "smart", "json": True, "in_instance": False,
            "request_id": None,
            "resolved_instance": "default",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_configured_remote_uses_durable_transport_without_explicit_flag(self):
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 sources={"identity": "project:remote"},
                                 workspace_label="default", runtime_policy={
                                     "outputProfiles": {"agent": {"mode": "errors"}},
                                 })
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        submissions = []
        status_calls, output_calls = [], []
        accepted = {"ok": True, "status": "accepted", "job_id": "a" * 32,
                    "target": {"kind": "remote", "remote": "vps"}, "remote": "vps"}
        remote_transport = SimpleNamespace(
            submit=lambda submission: submissions.append(submission) or accepted,
            status=lambda remote, job_id, *, timeout, budget_seconds: status_calls.append(
                (remote, job_id, timeout)) or {
                    "ok": True, "job_id": job_id, "lifecycle": "succeeded", "exit_code": 0,
                },
            read_output=lambda remote, job_id, **kwargs: output_calls.append(
                (remote, job_id, kwargs)) or {
                    "ok": True, "job_id": job_id, "data": "remote-pass\n",
                    "cursor": "opaque-cursor", "has_more": False,
                },
        )
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=remote_transport), \
             patch("sandbox.core._remote.deploy_exact_working_tree"), \
             patch("sandbox.core._remote.ssh_run"), \
             patch("sandbox.core._remote.get_remote"), \
             patch("sandbox.core._remote.remote_sb_path"), \
             patch("sys.stdout", output):
            cmd_exec(None, self._args(output_profile="agent", request_id="exec-remote-1"))
        result = json.loads(output.getvalue())
        self.assertEqual(result["target"]["remote"], "vps")
        self.assertEqual(result["result"]["lifecycle"], "succeeded")
        self.assertEqual(result["output"]["data"], "remote-pass\n")
        self.assertEqual(status_calls, [("vps", "a" * 32, 20)])
        self.assertEqual(output_calls[0][2]["profile"], "agent")
        self.assertEqual(output_calls[0][2]["max_bytes"], 65536)
        self.assertEqual(submissions[0].output_profile_definition, {"mode": "errors"})
        self.assertEqual(submissions[0].project_identity, "project:remote")
        self.assertEqual(submissions[0].request_id, "exec-remote-1")
        self.assertEqual(
            submissions[0].source.identity,
            "sha256:" + hashlib.sha256("/project".encode()).hexdigest(),
        )

    def test_explicit_local_does_not_resolve_the_configured_remote(self):
        accepted = {"job_id": "b" * 32}
        submissions = []
        local_service = SimpleNamespace(
            submit=lambda submission: submissions.append(submission) or accepted,
            get=lambda _job_id: {"lifecycle": "succeeded"},
            read_output=lambda _job_id: {"data": "ok\n"},
        )
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: SimpleNamespace(
            kind="local", project_root="/project", remote_name=None, workspace_label="default",
            sources={"identity": "project:local"})),
            "job_service": local_service}
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sys.stdout", output):
            cmd_exec(None, self._args(local=True, detach=True, request_id="exec-local-1"))
        self.assertEqual(json.loads(output.getvalue()), {
            **accepted, "resume_cmd": f"sb job-status {'b' * 32} --local --wait --follow-children"})
        self.assertEqual(submissions[0].request_id, "exec-local-1")

    def test_explicit_named_remote_is_forwarded_to_the_shared_target_resolver(self):
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="named-vps",
                                 sources={"identity": "project:named"},
                                 workspace_label="qa", runtime_policy={})
        requests = []
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda request: requests.append(request) or target)}
        transport = SimpleNamespace(submit=lambda _submission: {
            "ok": True, "status": "accepted", "job_id": "d" * 32,
            "target": {"kind": "remote", "remote": "named-vps"},
        })
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=transport), \
                patch("sandbox.core._remote.deploy_exact_working_tree"), \
                patch("sandbox.core._remote.ssh_run"), \
                patch("sandbox.core._remote.get_remote"), \
                patch("sandbox.core._remote.remote_sb_path"), \
                patch("sys.stdout", StringIO()):
            cmd_exec(None, self._args(remote="named-vps", workspace="qa", project_dir="/review", detach=True))
        self.assertEqual(requests[0].project_dir, "/review")
        self.assertEqual(requests[0].remote, "named-vps")
        self.assertEqual(requests[0].workspace, "qa")
        self.assertEqual(requests[0].required_capability, "job.exec")

    def _follow_states(self, states, *, isatty=False, read_output=None, timeout=60):
        """Run ``exec --remote`` on a fake clock; ``states`` repeats its last entry."""
        job_id = "e" * 32
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 sources={"identity": "project:remote"},
                                 workspace_label="default", runtime_policy={})
        now, submitted = [0.0], []

        def status(_remote, _job_id, *, timeout, budget_seconds):
            state = states.pop(0) if len(states) > 1 else states[0]
            if isinstance(state, BaseException):
                raise state
            return {"ok": True, "job_id": job_id, **state}
        transport = SimpleNamespace(
            submit=lambda submission: submitted.append(submission) or {
                "ok": True, "status": "accepted", "job_id": job_id},
            status=status,
            read_output=read_output or (lambda *_args, **_kwargs: {
                "ok": True, "job_id": job_id, "data": "done\n", "cursor": "c", "has_more": False}))
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        output, errors, code = StringIO(), StringIO(), 0
        output.isatty = lambda: isatty
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=transport), \
             patch("sandbox.core._remote.deploy_exact_working_tree"), \
             patch("sandbox.core._remote.ssh_run"), \
             patch("sandbox.core._remote.get_remote"), \
             patch("sandbox.core._remote.remote_sb_path"), \
             patch("sandbox.commands.runtime.time.monotonic", side_effect=lambda: now[0]), \
             patch("sandbox.commands.runtime.time.sleep",
                   side_effect=lambda seconds: now.__setitem__(0, now[0] + max(seconds, .01))), \
             patch("sys.stdout", output), patch("sys.stderr", errors):
            try:
                cmd_exec(None, self._args(remote="vps", timeout=timeout, json=not isatty))
            except SystemExit as ended:
                code = ended.code
        self.assertEqual(len(submitted), 1)
        return code, output.getvalue(), errors.getvalue(), now[0]

    UNREADABLE = {"ok": False, "status": "unknown", "lifecycle": "unknown",
                  "error": "status unavailable"}

    def test_remote_exec_waits_to_its_limit_when_status_stays_unreadable(self):
        code, output, _errors, waited = self._follow_states([self.UNREADABLE])
        self.assertEqual(code, 75)
        self.assertGreater(waited, 60)
        result = json.loads(output)
        self.assertFalse(result["ok"])
        self.assertEqual(result["acceptance"], "accepted")
        self.assertEqual(result["job_id"], "e" * 32)
        self.assertEqual(result["resume_cmd"], "sb job-status " + "e" * 32
                         + " --remote vps --wait --follow-children")

    def test_remote_exec_status_shares_wait_deadline(self):
        import subprocess
        from sandbox.commands import runtime
        from sandbox.transports.remote_jobs import RemoteJobTransport
        for one_trip in (True, False):
            with self.subTest(one_trip=one_trip):
                now, trips = [0.0], []

                def spend(seconds, deadline):
                    limit = seconds if deadline is None else min(seconds, deadline - now[0])
                    now[0] += max(limit, 0)

                def ssh(_remote, _command, timeout=30, *, deadline=None):
                    trips.append("ssh")
                    spend(timeout, deadline)
                    raise subprocess.TimeoutExpired("ssh", timeout)

                def sb_path(_remote, *, deadline=None):
                    trips.append("home")
                    spend(15, deadline)
                    return "/srv/sb"
                if one_trip:
                    sb_path.shell_word = lambda _remote: "sb"
                transport = RemoteJobTransport(deploy=None, ssh_run=ssh, remote_sb_path=sb_path,
                                               remote_lookup=lambda _name: {"provisioned": True})
                output = StringIO()
                with patch("time.monotonic", side_effect=lambda: now[0]), \
                        patch("time.sleep", side_effect=lambda s: now.__setitem__(0, now[0] + s)), \
                        patch("sys.stdout", output), self.assertRaises(SystemExit) as ended:
                    runtime._follow_remote_exec(
                        transport, "vps", {"job_id": "e" * 32}, "e" * 32,
                        SimpleNamespace(deadline_seconds=60), "default", as_json=True)
                self.assertEqual(ended.exception.code, 75)
                self.assertGreater(len(trips), 1)
                self.assertLessEqual(now[0], 65)

    def test_remote_exec_survives_failed_status_reads(self):
        code, output, _errors, _waited = self._follow_states(
            [self.UNREADABLE, RuntimeError("reset"), {"lifecycle": "running"}, self.UNREADABLE,
             {"lifecycle": "succeeded", "exit_code": 0}])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["output"]["data"], "done\n")
        code, _output, _errors, _waited = self._follow_states(
            [self.UNREADABLE, {"lifecycle": "failed", "exit_code": 23}])
        self.assertEqual(code, 23)

    def test_remote_exec_stops_at_once_on_a_settled_status_failure(self):
        code, output, _errors, waited = self._follow_states(
            [{**self.UNREADABLE, "observation_settled": True}])
        self.assertEqual((code, waited), (1, 0.0))
        self.assertNotIn("resume_cmd", json.loads(output))

    def test_attached_remote_exec_rereads_a_page_after_a_failed_output_read(self):
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        cursors = []
        pages = [("one\n", "c1"), None, ("two\n", "c2"), ("", "c2")]

        def read_output(_remote, job_id, *, cursor=None, **_kwargs):
            cursors.append(cursor)
            page = pages.pop(0)
            if page is None:
                raise RemoteJobTransportError("reset")
            return {"ok": True, "job_id": job_id, "data": page[0], "cursor": page[1], "has_more": False}
        code, output, _errors, _waited = self._follow_states(
            [{"lifecycle": "running"}] * 3 + [{"lifecycle": "succeeded", "exit_code": 0}],
            isatty=True, read_output=read_output)
        self.assertEqual((code, output), (0, "one\ntwo\n"))
        self.assertEqual(cursors, [None, "c1", "c1", "c2"])

    def test_remote_exec_rejects_malformed_acceptance_without_claiming_success(self):
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 sources={"identity": "project:remote"},
                                 workspace_label="default", runtime_policy={})
        transport = SimpleNamespace(
            submit=lambda _submission: {"ok": True, "status": "accepted"},
            status=lambda *_args, **_kwargs: self.fail("malformed acceptance must not be followed"),
            read_output=lambda *_args, **_kwargs: self.fail("malformed acceptance must not read output"),
        )
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=transport), \
             patch("sandbox.core._remote.deploy_exact_working_tree"), \
             patch("sandbox.core._remote.ssh_run"), \
             patch("sandbox.core._remote.get_remote"), \
             patch("sandbox.core._remote.remote_sb_path"), \
             patch("sys.stdout", output), \
             self.assertRaises(SystemExit) as raised:
            cmd_exec(None, self._args(remote="vps", json=True))
        self.assertEqual(raised.exception.code, 1)
        result = json.loads(output.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual(result["acceptance"], "unknown")

    def test_remote_exec_failed_terminal_state_uses_child_exit_code(self):
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 sources={"identity": "project:remote"},
                                 workspace_label="default", runtime_policy={})
        accepted = {"ok": True, "status": "accepted", "job_id": "f" * 32}
        transport = SimpleNamespace(
            submit=lambda _submission: accepted,
            status=lambda _remote, job_id, *, timeout, budget_seconds: {
                "ok": True, "job_id": job_id, "lifecycle": "failed", "exit_code": 23,
            },
            read_output=lambda _remote, job_id, **_kwargs: {
                "ok": True, "job_id": job_id, "data": "child-failed\n",
                "cursor": "opaque-cursor", "has_more": False,
            },
        )
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=transport), \
             patch("sandbox.core._remote.deploy_exact_working_tree"), \
             patch("sandbox.core._remote.ssh_run"), \
             patch("sandbox.core._remote.get_remote"), \
             patch("sandbox.core._remote.remote_sb_path"), \
             patch("sys.stdout", output), \
             self.assertRaises(SystemExit) as raised:
            cmd_exec(None, self._args(remote="vps", json=True))
        self.assertEqual(raised.exception.code, 23)
        result = json.loads(output.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual(result["result"]["lifecycle"], "failed")
        self.assertEqual(result["output"]["data"], "child-failed\n")

    def test_attached_remote_exec_streams_cursor_pages_without_duplication(self):
        class TerminalOutput(StringIO):
            def isatty(self):
                return True

        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 sources={"identity": "project:remote"},
                                 workspace_label="default", runtime_policy={})
        accepted = {"ok": True, "status": "accepted", "job_id": "1" * 32}
        states = iter(("running", "succeeded"))
        pages = iter((
            {"ok": True, "job_id": "1" * 32, "data": "first-page\n",
             "cursor": "cursor-1", "has_more": False},
            {"ok": True, "job_id": "1" * 32, "data": "final-page\n",
             "cursor": "cursor-2", "has_more": False},
        ))
        output_calls = []
        def read_status(_remote, job_id, *, timeout, budget_seconds):
            lifecycle = next(states)
            return {"ok": True, "job_id": job_id, "lifecycle": lifecycle,
                    "exit_code": 0 if lifecycle == "succeeded" else None}

        transport = SimpleNamespace(
            submit=lambda _submission: accepted,
            status=read_status,
            read_output=lambda remote, job_id, **kwargs: output_calls.append(kwargs) or next(pages),
        )
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        output, errors = TerminalOutput(), StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=transport), \
             patch("sandbox.core._remote.deploy_exact_working_tree"), \
             patch("sandbox.core._remote.ssh_run"), \
             patch("sandbox.core._remote.get_remote"), \
             patch("sandbox.core._remote.remote_sb_path"), \
             patch("sandbox.commands.runtime.time.sleep", return_value=None), \
             patch("sys.stdout", output), patch("sys.stderr", errors):
            cmd_exec(None, self._args(remote="vps", json=False))
        self.assertEqual(output.getvalue(), "first-page\nfinal-page\n")
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual([call.get("cursor") for call in output_calls], [None, "cursor-1"])
        self.assertEqual([call["wait_seconds"] for call in output_calls], [2, 0])

    def test_remote_exec_wait_deadline_fails_with_accepted_receipt(self):
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 sources={"identity": "project:remote"},
                                 workspace_label="default", runtime_policy={})
        accepted = {"ok": True, "status": "accepted", "job_id": "2" * 32}
        status_calls = []
        transport = SimpleNamespace(
            submit=lambda _submission: accepted,
            status=lambda remote, job_id, *, timeout, budget_seconds: status_calls.append(timeout) or {
                "ok": True, "job_id": job_id, "lifecycle": "running",
            },
            read_output=lambda *_args, **_kwargs: self.fail("non-terminal JSON waits do not fetch output"),
        )
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.transports.remote_jobs.RemoteJobTransport", return_value=transport), \
             patch("sandbox.core._remote.deploy_exact_working_tree"), \
             patch("sandbox.core._remote.ssh_run"), \
             patch("sandbox.core._remote.get_remote"), \
             patch("sandbox.core._remote.remote_sb_path"), \
             patch("sandbox.commands.runtime.time.monotonic", side_effect=(0, 0, 0, 7)), \
             patch("sandbox.commands.runtime.time.sleep", return_value=None), \
             patch("sys.stdout", output), \
             self.assertRaises(SystemExit) as raised:
            cmd_exec(None, self._args(remote="vps", timeout=1, json=True))
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(status_calls, [6])
        result = json.loads(output.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual(result["acceptance"], "accepted")
        self.assertEqual(result["job_id"], "2" * 32)
        self.assertIn("resolved deadline", result["error"])

    def test_remote_exec_requires_zero_exit_code_for_succeeded_status(self):
        for terminal_fields in ({}, {"exit_code": True}, {"exit_code": 23}):
            with self.subTest(terminal_fields=terminal_fields):
                target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                         sources={"identity": "project:remote"},
                                         workspace_label="default", runtime_policy={})
                accepted = {"ok": True, "status": "accepted", "job_id": "3" * 32}
                state = {"ok": True, "job_id": accepted["job_id"],
                         "lifecycle": "succeeded", **terminal_fields}
                transport = SimpleNamespace(
                    submit=lambda _submission: accepted,
                    status=lambda _remote, _job_id, *, timeout, budget_seconds: state,
                    read_output=lambda *_args, **_kwargs: self.fail(
                        "malformed successful status must not read output"),
                )
                dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
                output = StringIO()
                with patch("sandbox.application.context.durable_job_dependencies",
                           return_value=dependencies), \
                     patch("sandbox.transports.remote_jobs.RemoteJobTransport",
                           return_value=transport), \
                     patch("sandbox.core._remote.deploy_exact_working_tree"), \
                     patch("sandbox.core._remote.ssh_run"), \
                     patch("sandbox.core._remote.get_remote"), \
                     patch("sandbox.core._remote.remote_sb_path"), \
                     patch("sys.stdout", output), \
                     self.assertRaises(SystemExit) as raised:
                    cmd_exec(None, self._args(remote="vps", json=True))
                self.assertEqual(raised.exception.code, 1)
                result = json.loads(output.getvalue())
                self.assertFalse(result["ok"])
                self.assertEqual(result["acceptance"], "accepted")
                self.assertIn("missing exit_code=0", result["error"])

    def test_in_instance_exec_bypasses_the_local_job_host_and_uses_compose_service(self):
        requests, invocations = [], []
        target = SimpleNamespace(kind="local", project_root="/remote/project", remote_name=None,
                                 workspace_label="qa", runtime_policy={})
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda request: requests.append(request) or target)}
        registry = SimpleNamespace(registry_find_instance=lambda _instance: {
            "root": "/remote/project", "label": "qa",
        })
        runtime = SimpleNamespace(invoke=lambda request: invocations.append(request) or OperationResult(
            True, "exec", "/remote/project", "compose", {"output": "v22.18.0\n"}))
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.commands.runtime.preflight_instance_capability", return_value=None), \
             patch("sandbox.commands.runtime._core", return_value=registry), \
             patch("sandbox.commands.runtime.runtime_service", return_value=runtime), \
             patch("sys.stdout", output):
            cmd_exec(None, self._args(local=True, workspace="qa", timeout=120,
                                      in_instance=True))
        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0].local)
        self.assertEqual(invocations[0].project_root, "/remote/project")
        self.assertEqual(invocations[0].operation, "exec")
        self.assertEqual(invocations[0].arguments, {"argv": ["npm", "test"], "timeout": 120})
        self.assertEqual(json.loads(output.getvalue())["output"], "v22.18.0\n")

    def test_in_instance_failed_exec_preserves_streams_and_child_exit_code(self):
        requests, invocations = [], []
        target = SimpleNamespace(kind="local", project_root="/remote/project", remote_name=None,
                                 workspace_label="qa", runtime_policy={})
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda request: requests.append(request) or target)}
        registry = SimpleNamespace(registry_find_instance=lambda _instance: {
            "root": "/remote/project", "label": "qa",
        })
        runtime = SimpleNamespace(invoke=lambda request: invocations.append(request) or OperationResult(
            False, "exec", "/remote/project", "compose", {
                "stdout": "jest output\n",
                "stderr": "compose: container exited\n",
                "exit_code": 23,
                "reason": {"code": "compose_exec_failed"},
            }))
        output, errors = StringIO(), StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.commands.runtime.preflight_instance_capability", return_value=None), \
             patch("sandbox.commands.runtime._core", return_value=registry), \
             patch("sandbox.commands.runtime.runtime_service", return_value=runtime), \
             patch("sys.stdout", output), patch("sys.stderr", errors), \
             self.assertRaises(SystemExit) as raised:
            cmd_exec(None, self._args(local=True, workspace="qa", timeout=120,
                                      in_instance=True, json=False))
        self.assertEqual(raised.exception.code, 23)
        self.assertEqual(output.getvalue(), "jest output\n")
        self.assertEqual(errors.getvalue(), "compose: container exited\n")
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(invocations), 1)

    def test_in_instance_failed_exec_json_is_one_envelope_with_child_exit_code(self):
        target = SimpleNamespace(kind="local", project_root="/remote/project", remote_name=None,
                                 workspace_label="qa", runtime_policy={})
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        registry = SimpleNamespace(registry_find_instance=lambda _instance: {
            "root": "/remote/project", "label": "qa",
        })
        runtime = SimpleNamespace(invoke=lambda _request: OperationResult(
            False, "exec", "/remote/project", "compose", {
                "stdout": "jest output\n",
                "stderr": "compose: container exited\n",
                "exit_code": 23,
                "reason": {"code": "compose_exec_failed"},
            }))
        output, errors = StringIO(), StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.commands.runtime.preflight_instance_capability", return_value=None), \
             patch("sandbox.commands.runtime._core", return_value=registry), \
             patch("sandbox.commands.runtime.runtime_service", return_value=runtime), \
             patch("sys.stdout", output), patch("sys.stderr", errors), \
             self.assertRaises(SystemExit) as raised:
            cmd_exec(None, self._args(local=True, workspace="qa", timeout=120,
                                      in_instance=True, json=True))
        self.assertEqual(raised.exception.code, 23)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["stdout"], "jest output\n")
        self.assertEqual(payload["stderr"], "compose: container exited\n")
        self.assertEqual(payload["exit_code"], 23)
        self.assertEqual(errors.getvalue(), "")

    def test_request_id_refuses_bare_direct_local_before_runtime_invocation(self):
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:local"})
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target)}
        runtime = SimpleNamespace(invoke=lambda _request: self.fail("direct runtime must not run"))
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.commands.runtime.runtime_service", return_value=runtime), \
             patch("sandbox.commands.runtime.die", side_effect=RuntimeError) as die:
            with self.assertRaises(RuntimeError):
                cmd_exec(None, self._args(request_id="exec-direct-local-1"))
        die.assert_called_once_with(
            "--request-id requires durable execution; add --detach or select --local/--remote")

    def test_request_id_refuses_hidden_in_instance_before_target_or_runtime(self):
        dependencies = {"target_service": self.fail}
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sandbox.commands.runtime.die", side_effect=RuntimeError) as die:
            with self.assertRaises(RuntimeError):
                cmd_exec(None, self._args(local=True, in_instance=True,
                                          request_id="exec-in-instance-1"))
        die.assert_called_once_with(
            "--request-id requires durable execution; add --detach or select --local/--remote")

    def test_exec_parser_exposes_request_id_without_changing_target_defaults(self):
        parser = __import__("argparse").ArgumentParser()
        configure_exec_parser(parser)
        args = parser.parse_args(["--request-id", "exec-parser-1", "--", "echo", "ok"])
        self.assertIsNone(args.project_dir)
        self.assertEqual(args.request_id, "exec-parser-1")
        self.assertFalse(args.local)
        self.assertIsNone(args.remote)
        self.assertFalse(args.detach)
        self.assertIn("--request-id", parser.format_help())

    def test_exec_help_exposes_target_and_finite_deadline_controls(self):
        result = subprocess.run([str(__import__("pathlib").Path(__file__).parent.parent / "sb"),
                                 "exec", "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        for option in ("--project-dir", "--local", "--remote", "--workspace", "--timeout", "--request-id"):
            self.assertIn(option, result.stdout)

    def test_detached_human_output_includes_target_workspace_and_deadline_source(self):
        accepted = {"job_id": "c" * 32, "target": {"kind": "local", "remote": None},
                    "workspace": "unit", "deadline": {"seconds": 120, "source": "explicit"}}
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 sources={"identity": "project:local"},
                                 workspace_label="unit", runtime_policy={})
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: target),
                        "job_service": SimpleNamespace(submit=lambda _submission: accepted)}
        output = StringIO()
        with patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
             patch("sys.stdout", output):
            cmd_exec(None, self._args(local=True, workspace="unit", timeout=120,
                                      detach=True, json=False))
        self.assertEqual(output.getvalue().strip(),
                         f"{'c' * 32} target=local workspace=unit deadline=120s source=explicit")


if __name__ == "__main__":
    unittest.main()
