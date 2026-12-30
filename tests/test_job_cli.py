import hashlib
import io
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands.jobs_runtime import (cmd_job_list,
                                          cmd_job_start, cmd_job_status, _emit_json_line,
                                          configure_list_parser, configure_output_parser,
                                          configure_start_parser, configure_status_parser)
from sandbox.jobs.registry import JobNotFound
from sandbox.transports.artifact_transfer import download_artifact_file


ROOT = Path(__file__).parent.parent


def _load_mcp_jobs_tool():
    fake_dependencies = types.ModuleType("dependencies")
    fake_dependencies.ToolDependencies = object
    path = ROOT / "mcp" / "wp-server" / "tools" / "jobs.py"
    spec = importlib.util.spec_from_file_location("sandbox_test_mcp_jobs", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"dependencies": fake_dependencies}):
        spec.loader.exec_module(module)
    return module


class JobCliTests(unittest.TestCase):
    def test_job_list_timing_from_retained_phases_carries_only_fixed_operation_names(self):
        from sandbox.jobs.listing import job_page

        base = {"job_id": "a" * 32, "kind": "server-cli",
                "accepted_at": "2026-12-27T05:11:00+00:00",
                "queued_at": "2026-12-27T05:11:00.100+00:00",
                "command_json": json.dumps(["/fixture/sb", "--strict-runtime", "host", "stack",
                                            "up", "--name", "privatevalue", "--token", "privatevalue"])}
        completed = {**base, "started_at": "2026-12-27T05:11:00.250+00:00",
                     "finished_at": "2026-12-27T05:13:00.250+00:00"}
        page = job_page([completed], limit=1, has_more=False)
        row = page["jobs"][0]
        self.assertEqual(row["operation"], "host stack up")
        self.assertEqual(row["timing"], {"accepted_to_start_seconds": 0.25, "queued_seconds": 0.15,
                                         "run_seconds": 120.0, "total_seconds": 120.25})
        self.assertNotIn("privatevalue", json.dumps(page))
        self.assertNotIn("command_json", row)
        self.assertEqual(job_page([row], limit=1, has_more=False), page)

        cancelled = {**base, "finished_at": completed["finished_at"],
                     "command_json": json.dumps(["sb", "secrets", "privatevalue"])}
        row = job_page([cancelled], limit=1, has_more=False)["jobs"][0]
        self.assertEqual(row["operation"], "server-cli")
        self.assertEqual(row["timing"], {"accepted_to_start_seconds": None, "queued_seconds": 120.15,
                                         "run_seconds": None, "total_seconds": 120.25})

    def test_job_list_names_the_runtime_and_detached_scan_without_printing_argv(self):
        from sandbox.jobs.listing import job_page

        for kind in ("runtime-exec", "wordpress-exec", "resource-scan", "unknown-private-kind"):
            row = job_page([{"kind": kind, "job_id": "a" * 32, "command_json": '["privatevalue"]'}],
                           limit=1, has_more=False)["jobs"][0]
            self.assertEqual(row.get("operation"), None if kind == "unknown-private-kind" else kind)
            self.assertNotIn("command_json", row)

    def test_mcp_old_page_is_unknown_and_cursor_remains_opaque(self):
        import base64
        tool = _load_mcp_jobs_tool()
        row = {"job_id": "a" * 32, "command_json": "must-not-appear"}
        transport = SimpleNamespace(list=lambda *args, **kwargs: {"jobs": [row]})
        with patch.object(tool, "_remote_transport", return_value=transport):
            result = tool.job_list(remote="fixture", limit=10)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["has_more"])
        self.assertEqual(result["page"]["completeness"], "unknown")
        self.assertNotIn("command_json", result["jobs"][0])
        cursor = result["next_cursor"]
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        self.assertEqual(decoded, {"job_id": "a" * 32})

    def test_output_parser_retains_invalid_wait_for_stable_json_error(self):
        parser = __import__("argparse").ArgumentParser()
        configure_output_parser(parser)
        valid = parser.parse_args(["a" * 32, "--wait-seconds", "20"])
        self.assertEqual(valid.wait_seconds, 20)
        invalid = parser.parse_args(["a" * 32, "--wait-seconds", "not-a-number"])
        self.assertEqual(invalid.wait_seconds, "not-a-number")
        self.assertIn("0-20 whole seconds", " ".join(parser.format_help().split()))
        self.assertIn("1-262144 bytes", " ".join(parser.format_help().split()))

    def test_output_parser_accepts_job_id_option_alias(self):
        parser = __import__("argparse").ArgumentParser()
        configure_output_parser(parser)
        args = parser.parse_args(["--job-id", "a" * 32, "--json"])
        self.assertIsNone(args.job_id)
        self.assertEqual(args.job_id_option, "a" * 32)

    def test_status_parser_accepts_job_id_option_alias(self):
        parser = __import__("argparse").ArgumentParser()
        configure_status_parser(parser)
        args = parser.parse_args(["--job-id", "b" * 32, "--json"])
        self.assertIsNone(args.job_id)
        self.assertEqual(args.job_id_option, "b" * 32)

    def test_cli_output_rejects_oversized_page_before_remote_lookup(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        parser = __import__("argparse").ArgumentParser()
        configure_output_parser(parser)
        args = parser.parse_args([
            "a" * 32, "--remote", "vps", "--max-bytes", "262145", "--json",
        ])
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as dependencies, \
                patch("sandbox.core._remote.get_remote") as remote_lookup, \
                redirect_stdout(output):
            with self.assertRaises(SystemExit) as raised:
                cmd_job_output(None, args)
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "ok": False, "code": "invalid_output_query",
            "error": "output page bytes must be between 1 and 262144",
        })
        dependencies.assert_not_called()
        remote_lookup.assert_not_called()

    def test_cli_output_rejects_invalid_wait_before_remote_lookup_with_json_failure(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        parser = __import__("argparse").ArgumentParser()
        configure_output_parser(parser)
        args = parser.parse_args(["a" * 32, "--remote", "vps", "--wait-seconds", "21", "--json"])
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as dependencies, \
                patch("sandbox.core._remote.get_remote") as remote_lookup, \
                redirect_stdout(output):
            with self.assertRaises(SystemExit) as raised:
                cmd_job_output(None, args)
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "ok": False, "code": "invalid_output_query",
            "error": "output wait must be between 0 and 20 seconds",
        })
        dependencies.assert_not_called()
        remote_lookup.assert_not_called()

    def test_cli_output_rejects_invalid_local_wait_before_service_with_same_json_failure(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        args = SimpleNamespace(remote=None, job_id="a" * 32, stream="combined", cursor=None,
                               offset=None, tail_bytes=None, lines=None, since=None,
                               max_bytes=1024, wait_seconds=-1, follow=False,
                               encoding="utf8", json=True, profile="full")
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as dependencies, \
                redirect_stdout(output):
            with self.assertRaises(SystemExit) as raised:
                cmd_job_output(None, args)
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "ok": False, "code": "invalid_output_query",
            "error": "output wait must be between 0 and 20 seconds",
        })
        dependencies.assert_not_called()

    def test_cli_follow_rejects_negative_wait_before_promoting_to_one(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        args = SimpleNamespace(remote=None, job_id="a" * 32, stream="combined", cursor=None,
                               offset=None, tail_bytes=None, lines=None, since=None,
                               max_bytes=1024, wait_seconds=-1, follow=True,
                               encoding="utf8", json=True, profile="full")
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as dependencies, \
                redirect_stdout(StringIO()):
            with self.assertRaises(SystemExit):
                cmd_job_output(None, args)
        dependencies.assert_not_called()

    def test_cli_follow_promotes_valid_zero_wait_after_validation(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        calls = []
        service = SimpleNamespace(
            read_output=lambda _job_id, query: calls.append(query) or {"ok": True, "data": "", "cursor": "c"},
            get=lambda _job_id: {"lifecycle": "succeeded"},
        )
        args = SimpleNamespace(remote=None, job_id="a" * 32, stream="combined", cursor=None,
                               offset=None, tail_bytes=None, lines=None, since=None,
                               max_bytes=1024, wait_seconds=0, follow=True,
                               encoding="utf8", json=True, profile="full")
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies",
                   return_value={"job_service": service}), redirect_stdout(StringIO()):
            cmd_job_output(None, args)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].wait_seconds, 1)

    def test_remote_follow_stops_with_bounded_status_recovery(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        transport = SimpleNamespace(
            read_output=lambda *args, **kwargs: {
                "ok": True, "job_id": "a" * 32, "data": "progress\n", "cursor": "c",
            },
            status=lambda *args, **kwargs: (_ for _ in ()).throw(
                RemoteJobTransportError("status probe stalled")),
        )
        args = SimpleNamespace(
            remote="vps", job_id="a" * 32, stream="combined", cursor=None,
            offset=None, tail_bytes=None, lines=None, since=None, max_bytes=1024,
            wait_seconds=0, follow=True, encoding="utf8", json=True, profile="full",
        )
        output = StringIO()
        with patch("sandbox.transports.remote_jobs.RemoteJobTransport",
                   return_value=transport), redirect_stdout(output):
            cmd_job_output(None, args)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0]["data"], "progress\n")
        self.assertEqual(rows[1]["status"], "unknown")
        self.assertEqual(rows[1]["follow"], "stopped")
    def test_job_acceptance_json_is_flushed_as_one_complete_line(self):
        class Output(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flush_count = 0

            def flush(self):
                self.flush_count += 1
                return super().flush()

        output = Output()
        with redirect_stdout(output):
            _emit_json_line({"ok": True, "status": "accepted", "job_id": "a" * 32})

        self.assertEqual(output.flush_count, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "ok": True, "status": "accepted", "job_id": "a" * 32,
        })

    def test_remote_job_list_translates_the_project_path_to_canonical_identity(self):
        parser = __import__("argparse").ArgumentParser()
        configure_list_parser(parser)
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            args = parser.parse_args([
                "--remote", "r", "--project-dir", str(project),
                "--workspace", "unit", "--json",
            ])
            expected_identity = "project:" + hashlib.sha256(
                f"{project}\0default".encode()).hexdigest()
            target = SimpleNamespace(
                project_root=str(project),
                sources={"identity": expected_identity},
            )
            captured = []
            output = StringIO()
            with patch("sandbox.core._remote.get_remote", return_value={"provisioned": True}), \
                    patch("sandbox.core._remote.remote_sb_path", return_value="/srv/sandbox/sb-src/sb"), \
                    patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                        "target_service": SimpleNamespace(resolve=lambda _request: target),
                        "job_service": SimpleNamespace(list=lambda _query: []),
                    }), \
                    patch("sandbox.transports.remote_jobs.RemoteJobTransport.list",
                          autospec=True,
                          side_effect=lambda _transport, *positional, **keywords:
                          captured.append((positional, keywords)) or {"jobs": []}), \
                    redirect_stdout(output):
                cmd_job_list(None, args)

        self.assertEqual(captured, [(('r',), {
            "limit": 50,
            "project_identity": expected_identity,
            "workspace": "unit",
            "active_only": False,
        })])
        response = json.loads(output.getvalue())
        self.assertEqual(response["jobs"], [])
        self.assertTrue(response["ok"])
        self.assertEqual(response["page"]["completeness"], "unknown")

    def test_job_list_rejects_a_malformed_controller_project_identity(self):
        parser = __import__("argparse").ArgumentParser()
        configure_list_parser(parser)
        args = parser.parse_args(["--project-identity", "not-a-digest", "--json"])
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as dependencies:
            with self.assertRaisesRegex(ValueError, "project identity"):
                cmd_job_list(None, args)
            dependencies.assert_not_called()

    def test_local_active_job_list_filters_at_the_repository_boundary(self):
        parser = __import__("argparse").ArgumentParser()
        configure_list_parser(parser)
        args = parser.parse_args(["--active-only", "--json"])
        captured = []
        output = StringIO()
        service = SimpleNamespace(
            list=lambda query: captured.append(query) or [{
                "job_id": "a" * 32, "lifecycle": "running",
                "workspace_label": "unit",
            }],
        )
        with patch(
                "sandbox.commands.jobs_runtime.durable_job_dependencies",
                return_value={"target_service": None, "job_service": service}), \
                redirect_stdout(output):
            cmd_job_list(None, args)
        self.assertEqual(captured, [{"limit": 50, "active_only": True}])
        self.assertEqual(len(json.loads(output.getvalue())["jobs"]), 1)

    def test_status_and_output_accept_local_selector_like_start(self):
        import argparse
        from sandbox.commands.jobs_runtime import configure_output_parser, configure_status_parser
        for configure in (configure_status_parser, configure_output_parser):
            parser = argparse.ArgumentParser()
            configure(parser)
            self.assertTrue(parser.parse_args(["a" * 32, "--local"]).local)
            with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                parser.parse_args(["a" * 32, "--local", "--remote", "r"])

    def test_start_names_the_wait_command_but_a_controllers_receipt_stays_unchanged(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})
        receipt = {"ok": True, "job_id": "a" * 32, "deadline": {"seconds": 900}}

        def start(*options):
            out, err = StringIO(), StringIO()
            with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: target),
                    "job_service": SimpleNamespace(submit=lambda _s: dict(receipt))}), \
                    patch("sandbox.commands.jobs_runtime._require_local_executable"), \
                    redirect_stdout(out), redirect_stderr(err):
                cmd_job_start(None, parser.parse_args(
                    ["--project-dir", "/project", "--local", *options, "--", "true"]))
            return out.getvalue(), err.getvalue()
        wait = "sb job-status " + "a" * 32 + " --local --wait"
        printed = json.loads(start("--json")[0])
        self.assertEqual(printed["resume_cmd"], wait + " --follow-children")
        self.assertEqual(printed["background_wait_cmd"], wait + " --max-seconds 900 --follow-children")
        out, err = start()
        self.assertNotIn("job-status", out)
        self.assertIn(printed["resume_cmd"], err)
        self.assertIn(printed["background_wait_cmd"], err)
        from_controller, err = start("--json", "--source-identity", "sha256:" + "a" * 64)
        self.assertEqual(json.loads(from_controller), receipt)
        self.assertEqual(err, "")

    def test_start_refuses_missing_local_executable_before_submission(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args(["--project-dir", "/project", "--local", "--json", "--",
                                  "definitely-not-a-real-binary-xyz"])
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})
        submitted = []
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                "target_service": SimpleNamespace(resolve=lambda _request: target),
                "job_service": SimpleNamespace(submit=lambda s: submitted.append(s)),
            }), redirect_stdout(output), self.assertRaises(SystemExit):
            cmd_job_start(None, args)
        self.assertEqual(submitted, [])
        self.assertEqual(json.loads(output.getvalue())["code"], "executable_unavailable")

    def test_a_credential_in_the_program_name_is_refused_before_it_can_be_printed(self):
        from sandbox.services.redaction import CredentialLikeArgv
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})
        for command in (("API_KEY=synthetic-fixture-value", "env"),
                        ("definitely-not-a-real-binary-xyz", "--password", "synthetic-fixture-value")):
            output = StringIO()
            with self.subTest(command=command[0]), \
                    patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                        "target_service": SimpleNamespace(resolve=lambda _request: target),
                        "job_service": SimpleNamespace(submit=self.fail)}), \
                    redirect_stdout(output), redirect_stderr(output), \
                    self.assertRaises(CredentialLikeArgv) as caught:
                cmd_job_start(None, parser.parse_args(
                    ["--project-dir", "/project", "--local", "--json", "--", *command]))
            self.assertEqual(caught.exception.error_code, "credential_like_argv")
            self.assertNotIn("synthetic-fixture-value", output.getvalue() + str(caught.exception))

    def _start_remote(self, *options, kind="remote"):
        """What ``job-start`` handed to the transport, its output, from a folder without Git."""
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        target = SimpleNamespace(kind=kind, project_root="/project", workspace_label="default",
                                 remote_name="vps" if kind == "remote" else None,
                                 runtime_policy={}, sources={"identity": "project:cli"})
        submitted, output = [], StringIO()
        from sandbox.transports.remote_jobs import RemoteJobRefused

        class Transport:
            def __init__(self, **_options): pass

            def submit(self, submission, **options):
                submitted.append((submission, options))
                return {"ok": True, "job_id": "a" * 32, "workspace": submission.workspace_label}
        with tempfile.TemporaryDirectory() as folder, \
                patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: target)}), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport), \
                redirect_stdout(output), redirect_stderr(StringIO()):
            try:
                cmd_job_start(None, parser.parse_args(
                    ["--project-dir", folder, "--json", *options, "--", "docker", "ps"]))
            except SystemExit:
                pass
            except RemoteJobRefused as exc:  # What ``sb`` prints for it.
                return submitted, exc.to_payload(remote="vps", operation="job-start")
        return submitted, json.loads(output.getvalue())

    def test_start_without_a_source_needs_no_checkout_and_gets_its_own_workspace(self):
        refused, payload = self._start_remote("--remote", "vps")
        self.assertEqual((refused, payload["code"]), ([], "source_not_git_checkout"))
        self.assertIn("--no-source", payload["hint"])
        labels = []
        for options in (("--remote", "vps"), ()):  # Named, or the project's own remote.
            ((submission, sent),), payload = self._start_remote("--no-source", *options)
            self.assertEqual(sent, {"without_source": True})
            self.assertEqual((submission.kind, submission.argv), ("exec", ("docker", "ps")))
            self.assertRegex(submission.workspace_label, r"\Ano-source-[0-9a-f]{24}\Z")
            self.assertTrue(payload["ok"])
            labels.append(submission.workspace_label)
        self.assertNotEqual(*labels)
        again = [self._start_remote("--no-source", "--request-id", "same")[0][0][0] for _ in range(2)]
        self.assertEqual(again[0].workspace_label, again[1].workspace_label)

    def test_start_without_a_source_refuses_options_that_need_one(self):
        for options in (("--workspace", "qa"), ("--cwd-relative", "src"), ("--source-commit", "a" * 40),
                        ("--source-identity", "sha256:a"), ("--source-dirty-digest", "b" * 64),
                        ("--source-content-digest", "sha256:" + "c" * 64),
                        ("--materialization-source-root", "/srv/a"), ("--execution-policy-json", "e30="),
                        ("--server-cli",), ("--exact-project-dir",), ("--local",)):
            with self.subTest(options=options):
                submitted, payload = self._start_remote("--no-source", *options)
                self.assertEqual((submitted, payload["code"]), ([], "no_source_conflict"))
                self.assertIn(options[0], payload["error"])
        submitted, payload = self._start_remote("--no-source", kind="local")
        self.assertEqual((submitted, payload["code"]), ([], "no_source_conflict"))
        self.assertIn("--remote NAME", payload["error"])

    def test_start_exact_project_dir_binds_the_named_source_root(self):
        """Host apply admission binds its job to the manifest's source root, which
        the resolver would widen to the enclosing checkout (feedback 20153592)."""
        from sandbox.config.facade import project_identity
        from sandbox.jobs.models import ResolvedTarget
        from sandbox.workspaces.repository import WorkspaceIndexError
        base = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, base, True)
        checkout = (base / "checkout").resolve()
        source = checkout / "stacks" / "wp-site"
        source.mkdir(parents=True)
        (base / "elsewhere").mkdir()
        # A link inside the project that resolves outside it.
        (checkout / "stacks" / "escape").symlink_to(base / "elsewhere", target_is_directory=True)
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)

        def start(project_dir, *flags, kind="local"):
            target = ResolvedTarget(project_root=str(checkout), kind=kind, remote_name=None,
                                    workspace_label="default", namespace="local:checkout",
                                    sources={"identity": "project:checkout"})
            submitted = []

            def submit(submission):
                submitted.append(submission)
                raise WorkspaceIndexError("workspace_alias_collision", "captured")
            args = parser.parse_args(["--project-dir", str(project_dir), *flags, "--local",
                                      "--json", "--", "true"])
            with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: target),
                    "job_service": SimpleNamespace(submit=submit),
                }), redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors, \
                    self.assertRaises(SystemExit):
                cmd_job_start(None, args)
            return submitted, errors.getvalue()

        widened, _ = start(source)
        self.assertEqual(widened[0].project_root, str(checkout))
        exact, _ = start(source, "--exact-project-dir")
        digest = "sha256:" + hashlib.sha256(str(source).encode()).hexdigest()
        self.assertEqual(exact[0].project_root, str(source))
        # The values `sandbox.delivery.admission.validate_durable_context` compares.
        self.assertEqual(exact[0].project_identity, project_identity({"root": source})["identity"])
        self.assertEqual(exact[0].source.identity, digest)
        same, _ = start(checkout, "--exact-project-dir")
        self.assertEqual(same[0].project_root, str(checkout))
        for project_dir, kind in ((base / "elsewhere", "local"), (source / ".." / ".." / "..", "local"),
                                  (checkout / "stacks" / "escape", "local"), (source, "remote")):
            with self.subTest(project_dir=project_dir, kind=kind):
                refused, errors = start(project_dir, "--exact-project-dir", kind=kind)
                self.assertEqual(refused, [])
                self.assertIn("invalid_project", errors)
                if kind == "remote":
                    self.assertIn("leave it out for a remote job", errors)
        self.assertIn("local jobs only", " ".join(parser.format_help().split()))

    def test_start_reports_workspace_ownership_refusal_as_typed_json(self):
        from sandbox.workspaces.repository import WorkspaceIndexError
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args(["--project-dir", "/project", "--local", "--json", "--", "true"])
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})

        def refuse(_submission):
            raise WorkspaceIndexError("workspace_alias_collision",
                                      "resource binding is already owned by another workspace")
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                "target_service": SimpleNamespace(resolve=lambda _request: target),
                "job_service": SimpleNamespace(submit=refuse),
            }), redirect_stdout(output), self.assertRaises(SystemExit):
            cmd_job_start(None, args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "workspace_alias_collision")
        self.assertFalse(payload["ok"])

    def test_cancel_of_finished_remote_job_is_terminal_not_retryable(self):
        from sandbox.commands.jobs_runtime import cmd_job_cancel
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        args = SimpleNamespace(remote="vps", job_id="f" * 32, force=False, json=True)
        output = StringIO()

        class Transport:
            def __init__(self, **_kw): pass
            def cancel(self, *_a, **_kw):
                raise RemoteJobTransportError(
                    "remote job control operation failed: error: already_terminal")
        with patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport), \
                redirect_stdout(output), self.assertRaises(SystemExit):
            cmd_job_cancel(None, args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "already_terminal")
        self.assertFalse(payload["retryable"])

    def _wait_start(self, lifecycle, exit_code):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args(["--project-dir", "/project", "--local", "--wait", "--", "false"])
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})
        accepted = {"ok": True, "job_id": "e" * 32, "target": {"kind": "local", "remote": None}}
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                "target_service": SimpleNamespace(resolve=lambda _request: target),
                "job_service": SimpleNamespace(
                    submit=lambda _submission: accepted,
                    get=lambda _job_id: {"lifecycle": lifecycle, "exit_code": exit_code,
                                         "termination_reason": None}),
            }), redirect_stdout(output):
            cmd_job_start(None, args)
        return output.getvalue()

    def test_start_wait_exits_nonzero_when_job_fails(self):
        with self.assertRaises(SystemExit) as raised:
            self._wait_start("failed", 1)
        self.assertEqual(raised.exception.code, 1)

    def test_start_wait_reports_success_and_exits_zero(self):
        self.assertIn("succeeded exit=0", self._wait_start("succeeded", 0))

    def test_start_parser_and_detached_acceptance_preserve_explicit_argv_context(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args([
            "--project-dir", "/project", "--local", "--workspace", "unit", "--timeout", "120",
            "--output-profile", "full", "--request-id", "request-1", "--", "python3", "-c", "print('ok')",
        ])
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="unit", runtime_policy={},
                                 sources={"identity": "project:cli"})
        captured = []
        accepted = {"ok": True, "job_id": "d" * 32, "target": {"kind": "local", "remote": None},
                    "workspace": "unit", "deadline": {"seconds": 120, "source": "explicit"}}
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                "target_service": SimpleNamespace(resolve=lambda _request: target),
                "job_service": SimpleNamespace(submit=lambda submission: captured.append(submission) or accepted),
            }), redirect_stdout(output):
            cmd_job_start(None, args)
        self.assertEqual(captured[0].argv, ("python3", "-c", "print('ok')"))
        self.assertEqual(captured[0].request_id, "request-1")
        self.assertEqual(captured[0].output_profile, "full")
        self.assertEqual(captured[0].project_identity, "project:cli")
        self.assertEqual(
            captured[0].source.identity,
            "sha256:" + hashlib.sha256("/project".encode()).hexdigest(),
        )
        self.assertIn("target=local workspace=unit deadline=120s source=explicit", output.getvalue())

    def test_start_parser_help_lists_builtin_profiles_and_default(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        expected = (
            "execution deadline profile (built-ins: exec, unit, integration, e2e, ci, "
            "overall, overnight; default: exec)"
        )

        profile = next(action for action in parser._actions if action.dest == "profile")
        self.assertIsNone(profile.default)
        self.assertIsNone(profile.choices)
        self.assertEqual(profile.help, expected)
        self.assertIn(expected, " ".join(parser.format_help().split()))

    def test_start_rejects_source_path_hash_as_project_identity_fallback(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args([
            "--project-dir", "/project", "--local", "--workspace", "unit",
            "--timeout", "120", "--", "echo", "ok",
        ])
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="unit", runtime_policy={}, sources={})
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                "target_service": SimpleNamespace(resolve=lambda _request: target),
                "job_service": SimpleNamespace(submit=lambda _submission: self.fail("submitted")),
            }):
            with self.assertRaisesRegex(ValueError, "canonical project identity"):
                cmd_job_start(None, args)

    def test_start_rejects_missing_or_malformed_explicit_argv(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args(["--local"])
        with patch("sandbox.commands.jobs_runtime._die", side_effect=RuntimeError("invalid usage")):
            with self.assertRaisesRegex(RuntimeError, "invalid usage"):
                cmd_job_start(None, args)

    def test_start_rejects_zero_timeout_before_submission(self):
        parser = __import__("argparse").ArgumentParser()
        configure_start_parser(parser)
        args = parser.parse_args(["--local", "--timeout", "0", "--", "echo", "ok"])
        target = SimpleNamespace(kind="local", project_root="/project", remote_name=None,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})
        service = SimpleNamespace(submit=lambda _submission: self.fail("must not submit"))
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                "target_service": SimpleNamespace(resolve=lambda _request: target), "job_service": service,
            }), patch("sandbox.commands.jobs_runtime._die", side_effect=RuntimeError("invalid timeout")):
            with self.assertRaisesRegex(RuntimeError, "invalid timeout"):
                cmd_job_start(None, args)

    def test_test_matrix_accepts_flags_after_mode_and_returns_isolated_children(self):
        import sandbox.cli as cli
        import sandbox.commands.debug as debug
        import sandbox.commands.jobs_runtime as jobs_runtime
        import sandbox.commands.migrate as migrate

        captured = []
        argv = [
            "sb", "test", "matrix", "--local", "--workspace", "cli-cell-a",
            "--workspace", "cli-cell-b", "--timeout", "60", "--json", "--",
            sys.executable, "-c", "print('cli-matrix')",
        ]

        def capture(_cfg, args):
            captured.append(args)

        core = SimpleNamespace(registry_all=lambda: {})
        with patch.object(sys, "argv", argv), \
                patch.object(cli, "COMMANDS", {"test": debug.cmd_test}), \
                patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "resolve_instances", return_value={}), \
                patch.object(cli, "_cwd_instance", return_value=None), \
                patch.object(cli, "_core", return_value=core), \
                patch.object(cli, "write_compose_files"), \
                patch.object(cli, "write_env_for_compose"), \
                patch.object(migrate, "maybe_auto_migrate"), \
                patch.object(migrate, "finalize_auto_migration", return_value=False), \
                patch.object(jobs_runtime, "cmd_job_matrix", side_effect=capture):
            cli.main()

        self.assertEqual(len(captured), 1)
        args = captured[0]
        self.assertTrue(args.local)
        self.assertIsNone(args.remote)
        self.assertEqual(args.workspace, ["cli-cell-a", "cli-cell-b"])
        self.assertEqual(args.timeout, 60)
        self.assertTrue(args.json)
        self.assertIsNone(args.spec_json)
        self.assertEqual(args.command, [sys.executable, "-c", "print('cli-matrix')"])

    def test_successful_status_reports_json_and_human_target_deadline_context(self):
        state = {"job_id": "a" * 32, "lifecycle": "succeeded", "health": "terminal",
                 "target_kind": "local", "workspace_label": "unit",
                 "deadline_seconds": 60, "deadline_source": "explicit"}
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies",
                   return_value={"job_service": SimpleNamespace(get=lambda _job_id: dict(state))}):
            output = StringIO()
            with redirect_stdout(output):
                cmd_job_status(None, SimpleNamespace(remote=None, job_id=state["job_id"], json=True))
            self.assertTrue(json.loads(output.getvalue())["ok"])
            output = StringIO()
            with redirect_stdout(output):
                cmd_job_status(None, SimpleNamespace(remote=None, job_id=state["job_id"], json=False))
            self.assertEqual(output.getvalue().strip(),
                             f"{state['job_id']} succeeded (terminal) target=local workspace=unit "
                             "deadline=60s source=explicit")

    def test_missing_local_status_returns_a_structured_remote_aware_error(self):
        job_id = "0" * 32
        service = SimpleNamespace(get=lambda _job_id: (_ for _ in ()).throw(
            JobNotFound("not in this ledger")))
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies",
                   return_value={"job_service": service}), redirect_stdout(output):
            with self.assertRaises(SystemExit) as exited:
                cmd_job_status(None, SimpleNamespace(remote=None, job_id=job_id, json=True))
        self.assertEqual(exited.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "ok": False,
            "code": "job_not_found",
            "job_id": job_id,
            "error": "job was not found in the local durable-job ledger",
            "hint": (
                "The job may belong to a configured remote; run `./sb remote list` "
                "and retry `./sb job-status <job-id> --remote <name> --json`."
            ),
        })

    def test_cli_artifact_get_rejects_invalid_bounds_before_transport(self):
        from sandbox.commands.jobs_runtime import cmd_job_artifact_get
        args = SimpleNamespace(remote=None, job_id="a" * 32, artifact_id="report",
                               offset=-1, max_bytes=1, output_file=None, json=True)
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as dependencies:
            with self.assertRaisesRegex(ValueError, "artifact offset"):
                cmd_job_artifact_get(None, args)
            dependencies.assert_not_called()

    def test_mcp_artifact_get_rejects_invalid_bounds_without_reading_a_chunk(self):
        module = _load_mcp_jobs_tool()
        service = SimpleNamespace(list_artifacts=lambda _job_id: (_ for _ in ()).throw(
            AssertionError("service must not be called")))
        module._job_service = service
        for offset, maximum in ((-1, 1), (0, 0), (0, 1_048_577)):
            result = module.job_artifact_get("a" * 32, "report", offset=offset, max_bytes=maximum)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "invalid_artifact_query")

    def test_cli_output_reports_stable_unavailable_error(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        service = SimpleNamespace(read_output=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("output_unavailable")))
        args = SimpleNamespace(remote=None, job_id="a" * 32, stream="combined", cursor=None,
            tail_bytes=None, max_bytes=1024, wait_seconds=0, follow=False,
            encoding="utf8", json=True)
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies",
                   return_value={"job_service": service}), redirect_stdout(output):
            cmd_job_output(None, args)
        result = json.loads(output.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "output_unavailable")

    def test_mcp_output_and_metrics_preserve_unavailable_errors(self):
        module = _load_mcp_jobs_tool()
        module._job_service = SimpleNamespace(
            read_output=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("output_unavailable")),
            read_metrics=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("metrics_unavailable")),
        )
        output = module.job_output("a" * 32)
        metrics = module.job_metrics("a" * 32)
        self.assertEqual(output["code"], "output_unavailable")
        self.assertEqual(metrics["code"], "metrics_unavailable")

    def test_output_file_downloads_all_chunks_and_validates_size_and_sha(self):
        payload = b"complete-artifact-payload"
        metadata = {"artifact_id": "report", "size_bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(), "status": "available"}
        offsets = []

        def fetch(offset):
            offsets.append(offset)
            return payload[offset:offset + 5]

        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "report.tar"
            download_artifact_file(destination, metadata, fetch)
            self.assertEqual(destination.read_bytes(), payload)
            self.assertGreater(len(offsets), 1)

    def test_output_file_failure_removes_temp_and_preserves_existing_destination(self):
        payload = b"new-payload"
        metadata = {"artifact_id": "report", "size_bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(), "status": "available"}

        def fetch(offset):
            if offset >= 4:
                return b"corrupt"
            return payload[offset:offset + 4]

        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "report.tar"
            destination.write_bytes(b"old")
            with self.assertRaisesRegex(RuntimeError, "size|sha256"):
                download_artifact_file(destination, metadata, fetch)
            self.assertEqual(destination.read_bytes(), b"old")
            self.assertEqual(list(destination.parent.glob(".report.tar.*")), [])


class JobIdPrefixRefusalTests(unittest.TestCase):
    """A job-id prefix is refused up front, not reported as a retryable transport error."""

    def test_status_prefix_is_invalid_job_id_without_transport_call(self):
        from sandbox.commands import jobs_runtime
        args = SimpleNamespace(job_id="cdc3a491", job_id_option=None, remote="scaleway-sandbox",
                               json=True)
        out = StringIO()
        with patch("sandbox.transports.remote_jobs.RemoteJobTransport") as transport, \
             redirect_stdout(out), self.assertRaises(SystemExit):
            jobs_runtime.cmd_job_status(None, args)
        transport.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["code"], "invalid_job_id")
        self.assertIs(payload["retryable"], False)

    def test_full_ids_pass_and_prefixes_fail_argument_type(self):
        import argparse
        from sandbox.commands.jobs_runtime import _job_id_argument
        self.assertEqual(_job_id_argument("a" * 32), "a" * 32)
        self.assertEqual(_job_id_argument("b" * 16), "b" * 16)
        for bad in ("cdc3a491", "A" * 32, "a" * 31, ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                _job_id_argument(bad)

    def test_job_retention_cli_parser_and_cursor_invocation(self):
        import argparse
        from sandbox.commands.jobs_runtime import configure_retention_parser, cmd_job_retention
        parser = argparse.ArgumentParser()
        configure_retention_parser(parser)
        args = parser.parse_args(["--retention-days", "14", "--limit", "50", "--cursor", "a" * 32, "--storage-pressure", "--json"])
        self.assertEqual(args.retention_days, 14)
        self.assertEqual(args.limit, 50)
        self.assertEqual(args.cursor_job_id, "a" * 32)
        self.assertTrue(args.storage_pressure)

        captured = {}
        fake_service = SimpleNamespace(
            retention_sweep=lambda **kwargs: captured.update(kwargs) or {
                "ok": True, "retention_days": kwargs.get("retention_days", 7),
                "storage_pressure": kwargs.get("storage_pressure", False), "cleaned": []
            }
        )
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={"job_service": fake_service}), redirect_stdout(output):
            cmd_job_retention(None, args)
        self.assertEqual(captured, {
            "retention_days": 14,
            "limit": 50,
            "storage_pressure": True,
            "cursor_job_id": "a" * 32,
        })
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["cleaned"], [])


class JobRetentionCliAcceptanceTests(unittest.TestCase):
    """End-to-end multi-process CLI acceptance for job retention and cursor continuation."""

    def test_job_retention_cli_two_child_processes_keyset_continuation_acceptance(self):
        """TWO separate OS child invocations must consume emitted CLI cursor over same disposable registry."""
        from datetime import datetime, timezone, timedelta
        from tests.subprocess_support import run_test_process
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        with tempfile.TemporaryDirectory() as temp:
            rt = Path(temp) / "runtime"
            (rt / "jobs").mkdir(parents=True)
            db_path = rt / "jobs" / "registry.sqlite3"
            repo = JobRepository(db_path)
            storage = JobStorage(rt, free_disk_reserve=0)
            now = datetime.now(timezone.utc)

            # 1. >= 200 completed/retained CI no-op prefix
            for i in range(205):
                row, _ = repo.accept(JobSubmission(
                    "ci", temp, "p", "local", f"ci-prefix-{i}",
                    ("echo", "ok"), 60, SourceIdentity("source"),
                    request_id=f"req-ci-{i}",
                ))
                jid = row["job_id"]
                repo.transition(jid, "running")
                repo.transition(jid, "succeeded", exit_code=0)
                fin_time = (now - timedelta(days=20, seconds=i)).isoformat().replace("+00:00", "Z")
                repo.connection.execute(
                    "UPDATE jobs SET finished_at=?, cleanup_state='completed', "
                    "workspace_authority_digest='digest-auth' WHERE job_id=?",
                    (fin_time, jid),
                )

            # 2. Older eligible target job
            target_row, _ = repo.accept(JobSubmission(
                "test", temp, "p", "local", "eligible-target",
                ("echo", "ok"), 60, SourceIdentity("source"),
                request_id="req-target",
            ))
            target_jid = target_row["job_id"]
            repo.transition(target_jid, "running")
            repo.transition(target_jid, "succeeded", exit_code=0)
            fin_time = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
            repo.connection.execute("UPDATE jobs SET finished_at=? WHERE job_id=?", (fin_time, target_jid))
            (storage.job_dir(target_jid, create=True) / "output").mkdir()
            (storage.job_dir(target_jid) / "output" / "data").write_text("ok")

            # 3. Active running job (must remain untouched)
            active_row, _ = repo.accept(JobSubmission(
                "test", temp, "p", "local", "active-job",
                ("echo", "ok"), 60, SourceIdentity("source"),
                request_id="req-active",
            ))
            active_jid = active_row["job_id"]
            repo.transition(active_jid, "running")
            (storage.job_dir(active_jid, create=True) / "output").mkdir()
            (storage.job_dir(active_jid) / "output" / "live").write_text("active-log")

            repo.close()

            # Child process 1: scans no-op prefix, reaches budget, returns cursor and truncated
            p1 = run_test_process(
                [sys.executable, "-m", "sandbox.cli", "job-retention", "--json", "--limit", "10", "--retention-days", "7"],
                env={"SANDBOX_RUNTIME": str(rt)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            res1 = json.loads(p1.stdout)
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["truncated"])
            self.assertIsNotNone(res1["cursor"])
            self.assertEqual(len(res1["cleaned"]), 0)

            # Child process 2: separate OS process consuming the emitted cursor
            p2 = run_test_process(
                [sys.executable, "-m", "sandbox.cli", "job-retention", "--json", "--limit", "10", "--retention-days", "7", "--cursor", res1["cursor"]],
                env={"SANDBOX_RUNTIME": str(rt)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            res2 = json.loads(p2.stdout)
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["truncated"])
            self.assertIsNone(res2["cursor"])
            self.assertEqual(len(res2["cleaned"]), 1)
            self.assertEqual(res2["cleaned"][0]["job_id"], target_jid)

            # Verify active job was not touched
            repo2 = JobRepository(db_path)
            self.assertEqual(repo2.get(active_jid)["lifecycle"], "running")
            self.assertTrue((storage.job_dir(active_jid) / "output" / "live").exists())
            repo2.close()

    def test_job_retention_sqlite_parameter_limit_safety(self):
        """Safe SQLite parameter limit via connection.setlimit without variable overflow."""
        import sqlite3
        from datetime import datetime, timezone, timedelta
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "registry.sqlite3"
            repo = JobRepository(db_path)
            now = datetime.now(timezone.utc)

            # If setlimit is supported on this SQLite build, restrict variable limit to 999
            if hasattr(repo.connection, "setlimit") and hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"):
                repo.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

            # Populate rows
            for i in range(50):
                row, _ = repo.accept(JobSubmission(
                    "test", temp, "p", "local", f"lim-{i}",
                    ("echo", "ok"), 60, SourceIdentity("source"),
                    request_id=f"req-lim-{i}",
                ))
                repo.transition(row["job_id"], "running")
                repo.transition(row["job_id"], "succeeded", exit_code=0)
                fin_time = (now - timedelta(days=10, seconds=i)).isoformat().replace("+00:00", "Z")
                repo.connection.execute("UPDATE jobs SET finished_at=? WHERE job_id=?", (fin_time, row["job_id"]))

            # list_retention_candidates must execute safely without OperationalError
            cands = repo.list_retention_candidates(limit=20)
            self.assertEqual(len(cands), 20)
            repo.close()

    def test_job_retention_cli_missing_or_invalid_cursor_semantics(self):
        """Unknown or invalid cursor fails with clean validation error without crashing registry."""
        from tests.subprocess_support import run_test_process
        from sandbox.jobs.registry import JobRepository

        with tempfile.TemporaryDirectory() as temp:
            rt = Path(temp) / "runtime"
            (rt / "jobs").mkdir(parents=True)
            db_path = rt / "jobs" / "registry.sqlite3"
            repo = JobRepository(db_path)
            repo.close()

            # Non-existent cursor
            p = run_test_process(
                [sys.executable, "-m", "sandbox.cli", "job-retention", "--json", "--cursor", "0" * 32],
                env={"SANDBOX_RUNTIME": str(rt)},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p.returncode, 0)
