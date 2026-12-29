"""One call instead of several: `host --wait`, server-recorded logs, and plain output notes."""

from __future__ import annotations

import argparse
import base64
import io
import json
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application import job_wait
from sandbox.application.job_wait import JobObserver
from sandbox.commands import host_stack, jobs_runtime
from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import host_wait, server_cli_dispatch, server_logs
from tests.subprocess_support import run_test_process, synthetic_environment

JOB, CHILD = "a" * 32, "b" * 32


class HostWaitFlagTests(unittest.TestCase):
    def test_the_flag_never_reaches_the_server_job(self):
        args = SimpleNamespace(wait=True, _server_cli_argv=[
            "host", "stack", "down", "--wait", "--name", "x", "--lock-wait", "5"])
        self.assertTrue(host_wait.take(args))
        self.assertEqual(args._server_cli_argv,
                         ["host", "stack", "down", "--name", "x", "--lock-wait", "5"])
        untouched = SimpleNamespace(wait=False, _server_cli_argv=["host", "plan"])
        self.assertFalse(host_wait.take(untouched))
        self.assertEqual(untouched._server_cli_argv, ["host", "plan"])

    def test_other_host_commands_refuse_it(self):
        for action, sub in (("plan", None), ("status", None), ("destroy", None), ("stack", "ttl"), ("logs", None)):
            with self.subTest(action=action, sub=sub), redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as raised:
                server_cli_dispatch.dispatch_host_if_selected(SimpleNamespace(
                    action=action, image_action=sub, wait=True, remote="r", _server_cli_argv=[]))
            self.assertNotEqual(raised.exception.code, 0)
            self.assertIn("host stack up", err.getvalue())


class HostWaitResultTests(unittest.TestCase):
    RECEIPT = {"ok": True, "status": "accepted", "job_id": JOB, "request_id": "req-1",
               "resume_cmd": "old", "deadline": {"seconds": 900}}

    def finish(self, states, outputs, *, as_json=True, **options):
        """Run ``finish`` against scripted job states; returns (exit code, stdout, stderr)."""
        now = [0.0]

        class Owner:
            def read_output(self, _remote, job_id, **_query):
                return {"data": outputs.get(job_id, "")}

        def read(job_id):
            script = states[job_id]
            return script.pop(0) if len(script) > 1 else script[0]

        def observe(remote):
            return JobObserver(read, remote=remote, interval=2.0, clock=lambda: now[0],
                               sleep=lambda s: now.__setitem__(0, now[0] + s),
                               read_tail=lambda job_id, *_rest, **_query: outputs.get(job_id)), Owner()
        out, err, code = io.StringIO(), io.StringIO(), 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                host_wait.finish(dict(self.RECEIPT), remote="box", as_json=as_json, observe=observe,
                                 **options)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def parent(lifecycle="succeeded", child=False):
        state = {"job_id": JOB, "lifecycle": lifecycle}
        if child:
            state["child_jobs"] = [{"job_id": CHILD, "request_id": "n"}]
        return state

    def test_success_prints_one_document_with_the_commands_own_result(self):
        child = {"job_id": CHILD, "lifecycle": "succeeded", "parent_job_id": JOB, "request_id": "n"}
        code, out, err = self.finish(
            {JOB: [self.parent("running"), self.parent(child=True)], CHILD: [child]},
            {JOB: '{"job_id": "outer"}\n', CHILD: 'building\n{"ok": true, "url": "https://x"}\n'})
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 1)
        payload = json.loads(out)
        self.assertEqual((payload["ok"], payload["status"]), (True, "succeeded"))
        self.assertEqual(payload["result"], {"ok": True, "url": "https://x"})
        self.assertIsNone(payload["resume_cmd"])
        self.assertIn(JOB, err)

    def test_failure_exits_one_and_keeps_the_commands_own_refusal(self):
        code, out, _err = self.finish(
            {JOB: [{**self.parent("failed"), "exit_code": 1}]},
            {JOB: '{"ok": false, "code": "stack_not_owner", "error": "belongs to bob"}\n'})
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIs(payload["ok"], False)
        self.assertEqual((payload["code"], payload["error"]), ("stack_not_owner", "belongs to bob"))

    def joined_plan(self, printed, *, as_json, failed=True, action="plan"):
        """`host ACTION --name` through the joined dispatch, for a server job that printed this."""
        state = {"job_id": JOB, "lifecycle": "failed" if failed else "succeeded", "exit_code": int(failed),
                 "log_digest": "last lines\n" + printed.strip().splitlines()[-1][:200]}
        page = {"data": base64.b64encode(printed.encode()).decode(), "has_more": False}
        observer = JobObserver(lambda _job: state, remote="box", interval=2.0,
                               sleep=lambda _seconds: None,
                               read_tail=lambda *_args, **_query: {"data": printed[-2000:]})
        owner = SimpleNamespace(read_output=lambda *_args, **_query: page)
        args = SimpleNamespace(
            action=action, image_action=None, remote="box", name="pr-7", target=None, project_dir=None,
            template=None, environment=None, confirm=False, plan=False, request_id="req-1",
            timeout=None, json=as_json,
            _server_cli_argv=["host", action, "--remote", "box", "--name", "pr-7",
                              *(["--json"] if as_json else [])])
        out, code = io.StringIO(), 0
        with patch("sandbox.application.server_cli.server_cli_context_if_selected", return_value=None), \
                patch("sandbox.core._remote.get_remote",
                      return_value={"joined": True, "control_transport": "tailscale"}), \
                patch("sandbox.application.server_cli.dispatch_server_cli",
                      return_value=dict(self.RECEIPT)) as submit, \
                patch.object(host_wait, "_observer", return_value=(observer, owner)), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            try:
                self.assertTrue(server_cli_dispatch.dispatch_host_if_selected(args))
            except SystemExit as exc:
                code = exc.code
        submit.assert_called_once()
        return code, out.getvalue()

    def test_joined_host_plan_relays_blockers_in_text_and_json(self):
        for cause, message in hosting_cmd._WILDCARD_BLOCKERS.items():
            blocker = {"code": "wildcard_certificate_unavailable", "cause": cause, "message": message}
            plan = {"ok": False, "project": "site", "environment": "sandbox", "blockers": [blocker],
                    "routes": [{"mode": "serve", "hostname": f"h{index}.example.test"}
                               for index in range(80)]}
            for as_json in (True, False):
                with self.subTest(cause=cause, as_json=as_json):
                    server = io.StringIO()
                    with redirect_stdout(server):
                        hosting_cmd._emit(plan, as_json)
                    code, out = self.joined_plan(server.getvalue(), as_json=as_json)
                    self.assertEqual(code, 1)
                    if as_json:
                        self.assertEqual(json.loads(out), {**plan, "job_id": JOB})
                    else:
                        self.assertEqual(
                            out, f"  blocker: wildcard_certificate_unavailable ({cause}): {message}\n")

    def plan_text(self, *blockers, target=None):
        server = io.StringIO()
        with redirect_stdout(server):
            hosting_cmd._emit({"project": "site", "environment": "sandbox", "blockers": list(blockers),
                               "routes": [{"mode": "serve", "hostname": "h.example.test", "target": target}]
                               + [{"mode": "serve", "hostname": f"h{index}.example.test"}
                                  for index in range(80)]}, False)
        return server.getvalue()

    def test_joined_blocked_plan_omits_configured_alias_target(self):
        from tests.test_host_share import _environment, _validate
        marker = "synthetic-Q7vX2mN9pL4kT8wR"
        environment = _environment()
        environment["host"]["aliases"].append(
            {"hostname": "extra.dev.example.test", "mode": "serve", "target": marker})
        self.assertIn(marker, [route.get("target") for route in _validate(environment)["routes"]])
        for blocker in (hosting_cmd._wildcard_blocker("acme_client_missing"),
                        hosting_cmd._origin_blocker("box")):
            with self.subTest(code=blocker["code"]):
                printed = self.plan_text(blocker, target=marker)
                self.assertIn(marker, printed)
                code, out = self.joined_plan(printed, as_json=False)
                self.assertEqual((code, out), (1, hosting_cmd._blocker_line(blocker) + "\n"))

    def test_joined_blocked_plan_prints_no_blocker_it_does_not_know(self):
        known = hosting_cmd._wildcard_blocker("refused")
        marker = "synthetic-Q7vX2mN9pL4kT8wR"
        for unknown in ({**known, "message": marker}, {**known, "cause": marker},
                        {**known, "code": marker}, {**known, "message": known["message"] + marker},
                        hosting_cmd._origin_blocker("other")):
            for blockers in ((unknown,), (unknown, known), (known, unknown)):
                with self.subTest(blockers=blockers):
                    text = self.plan_text(*blockers)
                    self.assertEqual(hosting_cmd.known_blocker_lines(text, "box"), [])
                    code, out = self.joined_plan(text, as_json=False)
                    self.assertEqual(code, 1)
                    self.assertIn(f"{JOB} status=failed", out)
        # A remote name that is not a valid one never becomes a known text.
        bad = f"Box {marker}"
        self.assertEqual(hosting_cmd.known_blocker_lines(
            self.plan_text(hosting_cmd._origin_blocker(bad)), bad), [])

    def test_joined_non_plan_read_ending_in_blocker_like_line_keeps_job_outcome(self):
        printed = self.plan_text(hosting_cmd._wildcard_blocker("refused"))
        for action in ("status", "diagnose"):
            with self.subTest(action=action):
                code, out = self.joined_plan(printed, as_json=False, action=action)
                self.assertEqual(code, 1)
                self.assertTrue(out.startswith(f"{JOB} status=failed"), out)

    def test_a_joined_plan_that_failed_for_another_reason_keeps_the_job_outcome(self):
        code, out = self.joined_plan("site / sandbox\n  serve: h.example.test\n", as_json=False)
        self.assertEqual(code, 1)
        self.assertIn(f"{JOB} status=failed", out)

    def test_a_timeout_the_server_command_refused_has_a_hint(self):
        refusal = "error: --timeout is only available with `host image build-local` or `push-local`\n"
        for text, given, hinted in ((refusal, True, True), (refusal, False, False), ("error: x\n", True, False)):
            for as_json in (True, False):
                with self.subTest(text=text, given=given, as_json=as_json):
                    code, out, _err = self.finish({JOB: [self.parent("failed")]}, {JOB: text},
                                                  as_json=as_json, timeout_given=given)
                    self.assertEqual(code, 1)
                    self.assertEqual("without --timeout" in out, hinted)
                    self.assertIn(text.strip(), json.loads(out)["tail_output"] if as_json else out)

    def test_a_job_still_running_exits_75_with_the_wait_command(self):
        code, out, _err = self.finish({JOB: [self.parent("running")]}, {})
        self.assertEqual(code, 75)
        self.assertEqual(json.loads(out)["resume_cmd"], job_wait.resume_command(JOB, "box"))

    def test_human_output_names_the_outcome(self):
        code, out, _err = self.finish({JOB: [self.parent()]}, {JOB: "{}\n"}, as_json=False)
        self.assertEqual((code, out.strip()), (0, f"{JOB} status=succeeded"))


class DeleteCommandOwnerTests(unittest.TestCase):
    ROW = {"kind": "stack", "slug": "pr-7", "owner": {"label": "Ann Lee"}}

    def command(self, owner):
        return host_stack._row_commands("box", self.ROW, owner)["delete_cmd"]

    def test_only_the_callers_own_stack_gets_the_owner(self):
        words = shlex.split(self.command("ann lee"))
        self.assertEqual(words[-2:], ["--owner", "Ann Lee"])
        self.assertNotIn("--owner", self.command("Bob"))
        self.assertNotIn("--owner", self.command(None))


class ServerRecordedLogsTests(unittest.TestCase):
    RECORDS = [
        {"kind": "stack", "slug": "pr-7", "project": "site-pr-7", "environment": "sandbox",
         "compose_project": "sandbox-host-site-pr-7-sandbox"},
        {"kind": "stack", "slug": "odd", "project": "site", "environment": "sandbox",
         "compose_project": "somebody-else"},
    ]

    def test_a_record_must_name_its_own_compose_project(self):
        find = server_logs.recorded
        self.assertEqual(find(self.RECORDS, name="pr-7", target=None), ("site-pr-7", "sandbox"))
        self.assertEqual(find(self.RECORDS, name=None, target="site-pr-7/sandbox"),
                         ("site-pr-7", "sandbox"))
        self.assertIsNone(find(self.RECORDS, name="odd", target=None))
        self.assertIsNone(find(self.RECORDS, name="nope", target=None))
        self.assertIsNone(find(self.RECORDS, name="pr-7", target=None, environment="live"))

    def read(self, **options):
        commands = []

        def run(command):
            commands.append(command)
            if command.startswith("docker ps"):
                return (f"{'1' * 12} web\n{'2' * 12} db\n{'3' * 12} sandbox-login\n"
                        "not-an-id web\n" + "4" * 12 + " bad;name\n")
            return "web  | ready\n"
        output = server_logs.read_containers(run, "site", "sandbox", **{
            "lines": 20, "service": None, **options})
        return output, commands

    def test_reads_every_project_service_and_only_safe_names(self):
        output, commands = self.read()
        self.assertEqual(output, "web  | ready\n")
        self.assertIn("label=com.docker.compose.project=sandbox-host-site-sandbox", commands[0])
        self.assertIn(f"docker logs --tail 21 {'1' * 12} ", commands[1])
        self.assertIn(f"docker logs --tail 21 {'2' * 12} ", commands[1])
        for left_out in ("3" * 12, "4" * 12, "bad;name", "not-an-id"):
            self.assertNotIn(left_out, commands[1])

    def test_service_selects_one_and_an_unknown_one_lists_the_rest(self):
        _output, commands = self.read(service="db")
        self.assertNotIn("1" * 12, commands[1])
        self.assertIn("2" * 12, commands[1])
        with self.assertRaisesRegex(hosting_cmd.hosting.HostingError, "it has: db, sandbox-login, web"):
            self.read(service="nope")

    def test_replicas_each_keep_their_own_log_tail(self):
        first, second = "1" * 12, "2" * 12

        def run(command):
            if command.startswith("docker ps"):
                return f"{first} web\n{second} web\n"
            self.assertIn(f"web.{first}  | ", command)
            self.assertIn(f"web.{second}  | ", command)
            return (f"web.{first}  | older one\nweb.{first}  | ready one\n"
                    f"web.{second}  | older two\nweb.{second}  | ready two\n")

        result = server_logs.read_containers(run, "site", "sandbox", lines=1, service="web")
        self.assertEqual(result, f"web.{first}  | ready one\nweb.{second}  | ready two\n")

    def test_logs_fall_back_to_the_servers_record_and_redact(self):
        args = SimpleNamespace(
            action="logs", image_action=None, remote="box", name="pr-7", target=None, project_dir=None,
            environment=None, service="web", lines=5, apply_log=False, json=True)

        def run(_entry, command, timeout=0, *, private_output=False):
            self.assertEqual(private_output, "config --services" not in command)
            return (f"{'1' * 12} web\n" if command.startswith("docker ps")
                    else "web  | Authorization: Bearer abcdefghijklmnop123456\n")
        out = io.StringIO()
        with patch.object(hosting_cmd.remote, "get_remote", return_value={"ssh": "h", "provisioned": True}), \
                patch.object(host_stack, "_store", return_value=SimpleNamespace(
                    list=lambda: {"records": self.RECORDS})), \
                patch("sandbox.hosting.stack_registry.read", return_value={"stacks": {}}), \
                patch.object(hosting_cmd, "_remote_checked", side_effect=run), redirect_stdout(out):
            hosting_cmd.cmd_host({}, args)
        payload = json.loads(out.getvalue())
        self.assertEqual((payload["ok"], payload["project"]), (True, "site-pr-7"))
        self.assertNotIn("abcdefghijklmnop123456", payload["output"])

    def fallback(self, apply_log, text, *, lines=50):
        """``host logs --json`` through the server's record, with ``text`` as what the server sends."""
        args = SimpleNamespace(
            action="logs", image_action=None, remote="box", name="pr-7", target=None, project_dir=None,
            environment=None, service=None, lines=lines, apply_log=apply_log, json=True)
        commands, out = [], io.StringIO()

        def run(_entry, command, timeout=0, *, private_output=False):
            self.assertEqual(private_output, "config --services" not in command)
            commands.append(command)
            return f"{'1' * 12} web\n" if command.startswith("docker ps") else text
        with patch.object(hosting_cmd.remote, "get_remote", return_value={"ssh": "h", "provisioned": True}), \
                patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv"), \
                patch.object(host_stack, "_store", return_value=SimpleNamespace(
                    list=lambda: {"records": self.RECORDS})), \
                patch("sandbox.hosting.stack_registry.read", return_value={"stacks": {}}), \
                patch.object(hosting_cmd, "_remote_checked", side_effect=run), redirect_stdout(out):
            hosting_cmd.cmd_host({}, args)
        return json.loads(out.getvalue())["output"], commands[-1]

    def test_requested_tail_uses_the_extra_line_to_redact_prompt_responses(self):
        prompt = "2/3 [--admin_password=<password>] (Admin password.): "
        response = "synthetic first; synthetic last"
        result, command = self.fallback(True, f"{prompt}\n{response}\n", lines=1)
        self.assertIn(server_logs.CAPPED, command)
        self.assertEqual(result, "[REDACTED]\n")

        result, command = self.fallback(
            False, f"init | {prompt}\nweb  | ready\ninit | {response}\n", lines=1)
        self.assertIn("docker logs --tail 2", command)
        self.assertEqual(result, "web  | ready\ninit | [REDACTED]\n")

    def test_container_tail_drops_a_reply_whose_prompt_precedes_blank_context(self):
        container = "1" * 12
        response = "synthetic orphan reply"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / container).write_text(
                "1/2 [--admin_password=<password>] (Admin password.): \n\n\n"
                f"{response}\nready\n")
            fake_docker = root / "docker"
            fake_docker.write_text(
                f"#!/bin/sh\nif [ \"$1\" = ps ]; then printf '%s init\\n' '{container}'; "
                'else exec tail -n "$3" "$LOG_FIXTURE/$4"; fi\n')
            fake_docker.chmod(0o755)
            environment = synthetic_environment({"PATH": f"{root}:/usr/bin:/bin", "LOG_FIXTURE": directory})

            def run(command):
                result = run_test_process(["sh", "-c", command], env=environment, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            result = server_logs.read_containers(run, "site", "sandbox", lines=2, service=None)
        self.assertNotIn(response, result)
        self.assertTrue(result.endswith("init  | ready\n"))

    def test_apply_reader_keeps_prompt_context_through_blank_and_interleaved_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "apply.log"
            log.write_text("init | 1/2 [--admin_password=<password>] (Admin password.): \n"
                           "other | work\ninit | \nother | more\ninit | synthetic orphan reply\n")
            result = run_test_process(
                ["sh", "-c", hosting_cmd._host_apply_log_read_command(str(log), 1)],
                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(server_logs.safe_output(result.stdout, lines=1), "init | [REDACTED]\n")

    def test_capped_apply_log_hides_ambiguous_service_prefixes(self):
        text = "x" * 150 + "\nweb | busy\nweb | synthetic-sentinel\nstatus\nready\ndone\n"
        with patch.object(server_logs, "MAX_READ_BYTES", 128):
            result = server_logs.safe_output(text[-129:], lines=8)
        self.assertNotIn("sentinel", result)
        self.assertTrue(result.endswith("done\n"))

    def test_failed_container_reads_propagate_through_both_pipelines(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "docker"
            fake.write_text(
                "#!/bin/sh\nprintf 'partial log\\n'\ncase $4 in 111111111111) exit 17;; esac\n")
            fake.chmod(0o755)
            environment = synthetic_environment({"PATH": f"{directory}:/usr/bin:/bin"})
            def run(command):
                if command.startswith("docker ps"):
                    return "111111111111 a\n222222222222 b\n"
                result = run_test_process(["sh", "-c", command], env=environment,
                                          capture_output=True, text=True)
                self.assertEqual(result.returncode, 17)
                return ""
            server_logs.read_containers(run, "site", "sandbox", lines=5, service=None)

    def test_byte_capped_read_drops_a_possible_orphan_reply_for_each_source(self):
        text = ("x" * 150 + "\n"
                "web  | synthetic orphan reply one\ninit | synthetic orphan reply two\n"
                "web  | ready\ninit | installed\n")
        with patch.object(server_logs, "MAX_READ_BYTES", 128):
            result = server_logs.safe_output(text[-129:], by_service=True)
        self.assertTrue(result.startswith("[older output not shown"))
        self.assertNotIn("synthetic orphan reply", result)
        self.assertTrue(result.endswith("web  | ready\ninit | installed\n"))

    def test_recorded_logs_and_old_apply_logs_are_redacted_and_bounded(self):
        secret = "synthetic" + "Planted0123456789"
        for apply_log in (False, True):
            with self.subTest(apply_log=apply_log):
                output, command = self.fallback(apply_log, f"start\nDB_PASSWORD={secret}\nend\n")
                self.assertNotIn(secret, output)
                self.assertIn("start", output)
                self.assertIn("end", output)
                self.assertIn(server_logs.CAPPED, command)
                # The cut falls inside the secret's line, so its name is lost: the line goes.
                filler = ("x" * 99 + "\n") * (server_logs.MAX_READ_BYTES // 100)
                tail = f"{secret}\n" + filler + "end\n"
                tail = tail[:len(secret)] + "z" * (server_logs.MAX_READ_BYTES + 1 - len(tail)) + tail[len(secret):]
                self.assertEqual(len(tail), server_logs.MAX_READ_BYTES + 1)
                output, _command = self.fallback(apply_log, tail)
                self.assertLessEqual(len(output), server_logs.MAX_OUTPUT_BYTES + 100)
                self.assertNotIn(secret[1:], output)
                self.assertTrue(output.startswith("[older output not shown"))
                self.assertTrue(output.endswith("end\n"))

    def test_a_private_key_that_a_limit_cuts_is_never_shown(self):
        kind = " PRIVATE KEY-----"
        body = [f"SyntheticKeyLine{index:02d}" + "Ab9" * 15 for index in range(26)]
        key = ["-----BEGIN RSA" + kind, *body, "-----END RSA" + kind]
        filler = ["x" * 99] * (server_logs.MAX_OUTPUT_BYTES // 100)
        shown_cut = server_logs.MAX_OUTPUT_BYTES
        read_cut = server_logs.MAX_READ_BYTES
        cases = {
            # --lines cut the BEGIN line off.
            "lines": ["mid " + body[9], *key[11:], "after"],
            # The limit on what is shown falls inside the key.
            "shown": [*key, *["y" * (shown_cut - 600)], "after"],
            # The limit on what is read falls inside the key.
            "read": [*key, *filler, "y" * (read_cut - len("\n".join(filler)) - 600), "after"],
            # The log ends inside a key.
            "open": ["after", *key[:12]],
        }
        for name, lines in cases.items():
            for prefix in ("", "web  | "):
                with self.subTest(case=name, prefix=prefix):
                    text = "".join(f"{prefix}{line}\n" for line in lines)
                    output = server_logs.safe_output(text[-(read_cut + 1):], by_service=bool(prefix))
                    self.assertNotIn("SyntheticKeyLine", output)
                    self.assertIn("after", output)
                    self.assertLessEqual(len(output), shown_cut + 100)

    def test_a_cut_key_removes_only_its_own_services_lines(self):
        end = "-----END PRIVATE KEY-----"
        text = ("db   | ready\n\n"
                "web  | -----BEGIN PRIVATE KEY-----\nweb  | QUJD\nweb  | " + end + "\nweb  | kept\n"
                "api  | SyntheticKeyLine\napi  | " + end + " tail\napi  | up\n")
        self.assertEqual(server_logs.safe_output(text), (
            "db   | ready\n\nweb  | [REDACTED]\nweb  | kept\napi  | [REDACTED] tail\napi  | up\n"))

    def test_the_apply_log_command_sends_a_bounded_tail(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "apply.log"
            log.write_text(("y" * 1999 + "\n") * 900)
            result = run_test_process(
                ["sh", "-c", hosting_cmd._host_apply_log_read_command(str(log), 900)],
                capture_output=True, text=True)
        self.assertEqual((result.returncode, len(result.stdout)), (0, server_logs.MAX_READ_BYTES + 1))

    def test_a_manifest_target_reads_only_the_named_service(self):
        validated = {"project": "site", "environment": "live", "compose": {
            "service": "web", "background_services": ["worker"], "init_services": []}}
        commands = []

        def run(_entry, command, timeout=0, *, private_output=False):
            self.assertEqual(private_output, "config --services" not in command)
            commands.append(command)
            return "web\nworker\ndb\n" if "config --services" in command else "db | ok\n"
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv"), \
                patch.object(hosting_cmd, "_compose_prefix", return_value="docker compose"), \
                patch.object(hosting_cmd, "_remote_checked", side_effect=run):
            hosting_cmd._read_host_logs(validated, {}, lines=5, service="db")
            self.assertIn("--tail 6 db | tail -c 1048576", commands[-1])
            with self.assertRaisesRegex(hosting_cmd.hosting.HostingError, "no service 'x'"):
                hosting_cmd._read_host_logs(validated, {}, lines=5, service="x")


class OutputNoteTests(unittest.TestCase):
    ARGS = SimpleNamespace(job_id=JOB, remote="box", stream="stdout", max_bytes=1000,
                           encoding="utf8", profile="full")

    def notes(self, page, **options):
        err = io.StringIO()
        with redirect_stderr(err):
            job_wait.print_page_notes(page, self.ARGS, last=options.get("last", True))
        return err.getvalue()

    def printed(self, *options):
        """The JSON page that ``sb job-output JOB options --json`` prints on the machine that ran the job."""
        page = {"ok": True, "data": "QUJD[REDACTED]", "encoding": "utf8", "cursor": None, "has_more": False}
        service = SimpleNamespace(read_output=lambda *_args: dict(page))
        parser = argparse.ArgumentParser()
        jobs_runtime.configure_output_parser(parser)
        argv = [JOB, *options, *(() if "--json" in options else ("--json",))]
        args = parser.parse_args(argv)
        page.update(job_id=JOB, stream=args.stream)
        args._server_cli_argv = ("job-output", *argv)
        out = io.StringIO()
        with redirect_stdout(out), patch.object(
                jobs_runtime, "durable_job_dependencies", return_value={"job_service": service}):
            jobs_runtime.cmd_job_output({}, args)
        return json.loads(out.getvalue()), page

    def test_json_output_is_marked_for_everyone_who_types_the_command(self):
        for options in ((), ("--local",), ("--encoding", "base64"), ("--max-bytes", "1000"),
                        ("--encoding", "base64", "--max-bytes", "262144")):
            with self.subTest(options=options):
                self.assertIs(self.printed(*options)[0].get("data_removed"), True)

    def test_a_controllers_own_read_keeps_the_stored_page(self):
        from sandbox.transports.remote_jobs import RemoteJobTransport
        sent = []

        def ssh_run(_remote, command, **_options):
            sent.append(shlex.split(command)[1:])
            printed, _ = self.printed(*sent[-1][2:])
            return SimpleNamespace(returncode=0, stdout=json.dumps(printed), stderr="")
        transport = RemoteJobTransport(
            deploy=None, ssh_run=ssh_run, remote_lookup=lambda _name: {"ssh": "h", "provisioned": True},
            remote_sb_path=lambda _remote: "sb")
        transport.read_output("box", JOB)
        transport.read_output("box", JOB, stream="stdout", encoding="base64", wait_seconds=3)
        # The options sandbox.application.server_cli_exec reads a result with.
        transport.control("box", ["job-output", JOB, "--stream", "stdout", "--encoding", "base64",
                                  "--max-bytes", "65536"])
        self.assertEqual(len(sent), 3)
        for command in sent:
            with self.subTest(command=command):
                self.assertEqual(command[:2], ["job-output", JOB])
                printed, page = self.printed(*command[2:])
                self.assertEqual(printed, page)

    def test_a_cut_page_names_the_next_page(self):
        page = {"data": "x", "has_more": True, "cursor": "c:1:2"}
        text = self.notes(page)
        self.assertIn("output cut here", text)
        self.assertIn(f"sb job-output {JOB} --remote box --stream stdout --cursor c:1:2 --max-bytes 1000",
                      text)
        self.assertEqual(self.notes(page, last=False), "")
        self.assertEqual(self.notes({"data": "x", "has_more": False, "cursor": "c:1:2"}), "")

    def test_removed_data_is_named_in_both_forms_and_encodings(self):
        encoded = base64.b64encode(b"aaaa[REDACTION_FAILED]bbbb").decode()
        for page in ({"data": "x [REDACTED] y"}, {"data": encoded, "encoding": "base64"}):
            with self.subTest(page=page):
                self.assertIn("do not decode it", self.notes(page))
                marked = job_wait.marked_page(page)
                self.assertIs(marked["data_removed"], True)
                # The warning names the way to get the file whole.
                self.assertIn("sb job-artifact-get", marked["warning"])
                self.assertIn('"artifacts": ["PATH"]', marked["warning"])
                self.assertEqual(marked["data"], page["data"])
        clean = {"data": base64.b64encode(b"plain").decode(), "encoding": "base64"}
        self.assertIs(job_wait.marked_page(clean), clean)
        self.assertEqual(self.notes(clean), "")

    def test_a_long_base64_line_is_reported_as_damaged(self):
        from sandbox.services.redaction import StreamingRedactor
        redactor = StreamingRedactor()
        kept = redactor.feed(base64.b64encode(bytes(range(256)) * 600)) + redactor.finish()
        text = kept.decode() if isinstance(kept, bytes) else kept
        self.assertIn("do not decode it", self.notes({"data": text}))


class ReconcileRefusalTests(unittest.TestCase):
    def run_reconcile(self, error, **options):
        args = SimpleNamespace(**{"job_id": None, "confirm": False, "expected_plan": None,
                                  "limit": 200, "remote": None, "json": True, **options})
        out, err = io.StringIO(), io.StringIO()
        with patch.object(jobs_runtime, "durable_job_dependencies", side_effect=error), \
                redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            jobs_runtime.cmd_job_reconcile({}, args)
        self.assertEqual(raised.exception.code, 1)
        return out.getvalue(), err.getvalue()

    def test_refusals_are_typed_not_tracebacks(self):
        out, _ = self.run_reconcile(ValueError("some_code: what went wrong"))
        self.assertEqual(json.loads(out), {"ok": False, "status": "refused", "code": "some_code",
                                           "error": "what went wrong"})
        out, _ = self.run_reconcile(None, confirm=True)
        self.assertEqual(json.loads(out)["code"], "job_reconcile_refused")
        _, err = self.run_reconcile(None, confirm=True, json=False)
        self.assertIn("job_reconcile_refused: exact exec recovery", err)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
