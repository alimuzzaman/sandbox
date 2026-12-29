"""A failing `sb` command answers with a typed refusal, never a bare traceback.

First the last-resort boundary (``sandbox.cli_errors``), then one regression
test per traceback that callers reported, at the place that raised it.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox import cli_errors
from sandbox.cli_errors import ErrorBoundary, Refusal
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]
CREDENTIAL = "password=hunter2-synthetic"


def _tempdir(test: unittest.TestCase, **kwargs) -> Path:
    handle = tempfile.TemporaryDirectory(**kwargs)
    test.addCleanup(handle.cleanup)
    return Path(handle.name)


def _refused(test: unittest.TestCase, exc_type, call, *args, **kwargs) -> dict:
    """The public error object of the exception ``call`` raises."""
    with test.assertRaises(exc_type) as caught:
        call(*args, **kwargs)
    return cli_errors.describe(caught.exception)


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = _tempdir(self)
        for patcher in (patch.object(tempfile, "tempdir", str(self.temp)),
                        patch.dict(os.environ, {cli_errors.DEBUG_ENVIRONMENT: "",
                                                "SANDBOX_HOME": str(self.temp / "absent")})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_boundary(self, exc: BaseException, *argv: str):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
            with ErrorBoundary(list(argv)):
                raise exc
        self.assertEqual(stopped.exception.code, 1)
        return out.getvalue(), err.getvalue()

    def test_json_internal_error_is_one_object_and_keeps_the_traceback(self):
        out, err = self.run_boundary(KeyError("missing_field"), "status", "--json")
        payload = json.loads(out)
        self.assertEqual(err, "")
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIs(payload["ok"], False)
        self.assertEqual(payload["code"], "internal_error")
        self.assertEqual(payload["error"]["code"], "internal_error")
        self.assertEqual(payload["error"]["type"], "KeyError")
        self.assertIn("missing_field", payload["error"]["message"])
        saved = Path(payload["error"]["traceback_file"])
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertIn("Traceback (most recent call last)", saved.read_text())
        self.assertIn("run_boundary", saved.read_text())

    def test_plain_internal_error_is_one_error_line(self):
        out, err = self.run_boundary(ValueError("first\nsecond"), "status")
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertTrue(err.startswith("error: internal error (ValueError): first second"), err)
        self.assertIn(str(self.temp), err)

    def test_typed_refusal_keeps_its_code_and_writes_no_file(self):
        out, _ = self.run_boundary(Refusal("some_code", "cause; next step"), "x", "--json")
        self.assertEqual(json.loads(out), {"ok": False, "code": "some_code", "error": {
            "code": "some_code", "message": "cause; next step", "retryable": False}})
        _, err = self.run_boundary(Refusal("some_code", "cause; next step"), "x")
        self.assertEqual(err, "error: cause; next step (some_code)\n")
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_message_and_saved_traceback_are_redacted(self):
        for argv in (("x", "--json"), ("x",)):
            out, err = self.run_boundary(RuntimeError(f"login failed {CREDENTIAL}"), *argv)
            self.assertNotIn("hunter2", out + err)
            self.assertIn("login failed", out + err)
        saved = list(self.temp.iterdir())
        self.assertEqual(len(saved), 2)
        for path in saved:
            self.assertNotIn("hunter2", path.read_text())

    def test_failed_redaction_withholds_the_text(self):
        with patch("sandbox.services.redaction.redact_text", side_effect=RuntimeError("broken")):
            out, err = self.run_boundary(RuntimeError(CREDENTIAL), "x", "--json")
        error = json.loads(out)["error"]
        self.assertEqual((error["type"], error["message"]), ("RuntimeError", "no message"))
        self.assertNotIn("hunter2", Path(error["traceback_file"]).read_text() + err)

    def test_debug_switch_prints_the_traceback(self):
        with patch.dict(os.environ, {cli_errors.DEBUG_ENVIRONMENT: "1"}):
            out, err = self.run_boundary(KeyError("x"), "status", "--json")
        self.assertIn("Traceback (most recent call last)", err)
        self.assertNotIn("traceback_file", json.loads(out)["error"])

    def test_traceback_goes_to_stderr_when_it_cannot_be_saved(self):
        with patch.object(tempfile, "mkstemp", side_effect=OSError(28, "no space")):
            out, err = self.run_boundary(KeyError("x"), "status", "--json")
        self.assertEqual(json.loads(out)["code"], "internal_error")
        self.assertIn("Traceback (most recent call last)", err)

    def test_child_command_line_is_never_echoed(self):
        command = ["ssh", "someone@private-host"]
        for exc in (subprocess.TimeoutExpired(command, 15), subprocess.CalledProcessError(3, command)):
            out, _ = self.run_boundary(exc, "x", "--json")
            self.assertNotIn("private-host", out)

    def traceback_outputs(self, exc: BaseException) -> dict[str, str]:
        """Everything the boundary writes for ``exc``, saved and in debug mode."""
        out, err = self.run_boundary(exc, "x", "--json")
        saved = Path(json.loads(out)["error"]["traceback_file"]).read_text()
        with patch.dict(os.environ, {cli_errors.DEBUG_ENVIRONMENT: "1"}):
            debug = "".join(self.run_boundary(exc, "x", "--json"))
        return {"saved": saved, "json": out + err, "debug": debug}

    def test_traceback_omits_positional_subprocess_secret(self):
        secret = "hunter2secret"
        lists = (["/usr/bin/mysql", "--password", secret], ("mysql", "-p", secret),
                 [Path("/usr/bin/mysql"), b"-p", secret.encode()])
        cases = [kind(*args) for command in (*lists, f"mysql -p {secret}", f"MYSQL_PWD={secret} mysql")
                 for kind, args in ((subprocess.CalledProcessError, (3, command, secret, secret)),
                                    (subprocess.TimeoutExpired, (command, 15, secret, secret)))]
        for exc in cases:
            with self.subTest(repr(exc)):
                for name, text in self.traceback_outputs(exc).items():
                    self.assertNotIn(secret, text, name)
                    if name != "json":
                        self.assertIn(type(exc).__name__, text)
                        self.assertIn("run_boundary", text)
        saved = self.traceback_outputs(cases[0])["saved"]
        self.assertIn("Command <mysql with 2 arguments> returned non-zero exit status 3", saved)

    def test_traceback_omits_child_arguments_across_the_chain(self):
        secret = "hunter2secret"
        command = ["mysql", "-p", secret]
        child = subprocess.CalledProcessError(3, command)
        cause, context, suppressed = (RuntimeError(f"step failed: {child}") for _ in range(3))
        cause.__cause__ = child
        context.__context__ = child
        suppressed.__context__ = child
        suppressed.__suppress_context__ = True
        joined = RuntimeError(f"step failed: {shlex.join(command)}")
        joined.__cause__ = child
        noted = RuntimeError("step failed")
        noted.add_note(f"ran {command}")
        cases = {
            "cause": cause, "context": context, "suppressed": suppressed, "joined": joined, "noted": noted,
            "group": ExceptionGroup("step failed", [ValueError("other"), child]),
            "text only": RuntimeError(f"step failed: {command}"),
            "cut text": RuntimeError(f"step failed: {str(command)[:-4]}"),
        }
        for label, exc in cases.items():
            with self.subTest(label):
                for name, text in self.traceback_outputs(exc).items():
                    self.assertNotIn("hunter2", text, name)
                    self.assertIn("step failed", text, name)
        text = self.traceback_outputs(cause)["saved"]
        self.assertIn("direct cause of the following exception", text)
        self.assertLess(text.index("CalledProcessError"), text.index("RuntimeError"))
        self.assertNotIn("CalledProcessError", self.traceback_outputs(suppressed)["saved"])
        cause.error_code = "some_code"
        self.assertNotIn(secret, cli_errors.describe(cause)["message"])

    def test_a_cyclic_exception_chain_ends(self):
        first, second = RuntimeError("first"), RuntimeError("second")
        first.__cause__, second.__cause__ = second, first
        self.assertEqual(self.traceback_outputs(first)["saved"].count("RuntimeError: "), 2)

    def test_traceback_is_private_in_the_state_directory_and_bounded(self):
        home = self.temp.resolve() / "home"
        home.mkdir()
        with patch.dict(os.environ, {"SANDBOX_HOME": str(home)}), \
                patch.object(cli_errors, "TRACEBACKS_KEPT", 2):
            for _ in range(4):
                out, _err = self.run_boundary(KeyError("x"), "x", "--json")
        saved = Path(json.loads(out)["error"]["traceback_file"])
        self.assertEqual(saved.parent, home / "tracebacks")
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(saved.parent.stat().st_mode), 0o700)
        self.assertTrue(saved.exists())
        self.assertEqual(len(list(saved.parent.iterdir())), 2)

    def test_state_home_matches_the_shared_resolver(self):
        from sandbox.core._paths import _sandbox_base
        hint = self.temp / ".config" / "sandbox" / "home"
        hint.parent.mkdir(parents=True)
        for home, text in (("", ""), ("", "relative"), ("", str(self.temp / "chosen")),
                           (str(self.temp / "explicit"), str(self.temp / "chosen"))):
            hint.write_text(text + "\n")
            with self.subTest(home=home, hint=text), \
                    patch.dict(os.environ, {"HOME": str(self.temp), "SANDBOX_HOME": home}):
                self.assertEqual(cli_errors._state_home(), _sandbox_base())

    def test_traceback_does_not_create_a_missing_state_directory(self):
        out, _ = self.run_boundary(KeyError("x"), "x", "--json")
        self.assertEqual(Path(json.loads(out)["error"]["traceback_file"]).parent, self.temp)
        self.assertFalse((self.temp / "absent").exists())

    def test_interrupts_exits_and_closed_pipes_pass_unchanged(self):
        for exc in (KeyboardInterrupt(), SystemExit(75), BrokenPipeError(32, "closed")):
            out, err = StringIO(), StringIO()
            with self.subTest(type(exc).__name__), redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(type(exc)) as caught, ErrorBoundary(["x", "--json"]):
                    raise exc
                self.assertIs(caught.exception, exc)
            self.assertEqual(out.getvalue() + err.getvalue(), "")

    def test_json_flag_of_a_child_command_does_not_count(self):
        self.assertTrue(cli_errors.json_requested(["exec", "--json", "--", "x"]))
        self.assertFalse(cli_errors.json_requested(["exec", "--", "x", "--json"]))


class CommandLineTests(unittest.TestCase):
    """The installed entry point, end to end."""

    def sb(self, *argv, root=ROOT, **kwargs):
        base = _tempdir(self)
        home = base / "home"
        home.mkdir()
        return run_test_process(
            [sys.executable, str(root / "sb"), *argv],
            env={"SANDBOX_HOME": str(home), "SANDBOX_AUTO_UPDATE": "0", "TMPDIR": str(base),
                 "SANDBOX_PROJECT_ROOTS": str(base), **kwargs.pop("env", {})},
            cwd=str(ROOT), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_unknown_job_is_a_typed_refusal(self):
        for argv in (("job-artifact-get", "0123456789abcdef", "a"), ("job-artifacts", "0123456789abcdef")):
            with self.subTest(argv[0]):
                result = self.sb(*argv, "--json")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout)["error"]["code"], "job_not_found")
                self.assertEqual(result.stderr, "")
                plain = self.sb(*argv)
                self.assertEqual(plain.returncode, 1)
                self.assertEqual(len(plain.stderr.splitlines()), 1)
                self.assertTrue(plain.stderr.startswith("error: "), plain.stderr)

    def test_storage_authority_runs_through_the_dispatcher(self):
        result = self.sb("storage", "authority", "status", "--remote", "r",
                         "--project-identity", "p", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])

    def test_test_command_refuses_a_foreign_config_file_name(self):
        project = _tempdir(self)
        (project / "other.json").write_text("{}")
        result = self.sb("test", "unit", "--project-dir", str(project), "--config-file",
                         "other.json", "--json", env={"SANDBOX_PROJECT_ROOTS": str(project)})
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["code"], "config_file_invalid")
        self.assertIn("other.json", payload["error"]["message"])

    def test_incomplete_copy_names_the_missing_module(self):
        copy = _tempdir(self)
        for name in ("sb", "sandbox.yml"):
            shutil.copy2(ROOT / name, copy / name)
        shutil.copytree(ROOT / "sandbox", copy / "sandbox", ignore=shutil.ignore_patterns("__pycache__"))
        result = self.sb("status", "--json", root=copy)
        self.assertEqual(result.returncode, 1, result.stderr)
        error = json.loads(result.stdout)["error"]
        self.assertEqual(error["code"], "incomplete_installation")
        self.assertIn("sandbox_core", error["message"])


class SourceRefusalTests(unittest.TestCase):
    """One test per reported traceback that needs no process of its own."""

    def test_closed_stdin_at_a_confirmation(self):
        from sandbox.core._ui import ask_confirmation
        prompt = StringIO()
        out = StringIO()
        with patch("builtins.input", side_effect=EOFError), redirect_stdout(out):
            error = _refused(self, Refusal, ask_confirmation, "Sure? ", stream=prompt)
        self.assertEqual(error["code"], "confirmation_required")
        self.assertIn("--yes", error["message"])
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Sure? ", prompt.getvalue())

    def test_instance_delete_refuses_a_closed_stdin_before_any_change(self):
        from sandbox.commands import instances_cmd
        owner = {"root": "/synthetic/project", "runtime_mode": "herd", "server": "herd"}
        args = SimpleNamespace(action="delete", name="demo", yes=False, json=True, project_dir=None)
        out, err = StringIO(), StringIO()
        with patch.object(instances_cmd, "_core", return_value=SimpleNamespace(
                registry_find_instance=lambda _name: owner)), \
                patch.object(instances_cmd, "resolve_instances", return_value={"demo": {}}), \
                patch.object(instances_cmd, "compose") as compose, \
                patch.object(instances_cmd, "_cleanup_instance_routes") as routes, \
                patch("builtins.input", side_effect=EOFError), redirect_stdout(out), redirect_stderr(err):
            error = _refused(self, Refusal, instances_cmd._cmd_instance, {}, args)
        self.assertEqual(error["code"], "confirmation_required")
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Type the instance name 'demo'", err.getvalue())
        compose.assert_not_called()
        routes.assert_not_called()

    def test_cache_clear_refuses_a_closed_stdin_before_any_change(self):
        from sandbox.commands import cache
        with patch.object(cache, "dl_cache_info", return_value={
                "dir": "d", "total_files": 1, "total_bytes": 1, "layers": []}), \
                patch.object(cache, "dl_cache_clear") as clear, \
                patch("builtins.input", side_effect=EOFError), redirect_stdout(StringIO()):
            error = _refused(self, Refusal, cache.cmd_cache, {}, SimpleNamespace(action="clear"))
        self.assertEqual(error["code"], "confirmation_required")
        clear.assert_not_called()

    def test_dirty_overlay_names_the_file_and_the_next_step(self):
        from sandbox.core import _remote
        root = _tempdir(self)
        (root / "real").write_text("x")
        (root / "link").symlink_to("real")
        (root / "folder").mkdir()
        for name in ("link", "folder", "../outside"):
            with self.subTest(name):
                error = _refused(self, ValueError, _remote.overlay_member, root, name)
                self.assertEqual(error["code"], "dirty_overlay_unsupported")
                self.assertTrue(error["message"].startswith("dirty deployment identity "))
                self.assertIn(name, error["message"])
                self.assertIn("commit", error["message"])
        with patch.object(_remote, "filter_appledouble_paths", side_effect=lambda names: (names, [])):
            error = _refused(self, ValueError, _remote.snapshot_dirty_overlay, root, "", ["real"], max_bytes=0)
        self.assertEqual(error["code"], "dirty_overlay_unsupported")

    def test_full_job_storage_is_refused_before_a_job_exists(self):
        from sandbox.application.job_service import JobService
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage, StoragePressureError
        temp = _tempdir(self)
        repository = JobRepository(temp / "registry.sqlite")
        service = JobService(repository, JobStorage(temp, free_disk_reserve=2 ** 62), None,
                             launcher=lambda _descriptor: self.fail("must not launch"))
        item = JobSubmission("test", str(temp), "p", "local", "default", ("true",), 60,
                             SourceIdentity("source"), request_id="disk-1")
        error = _refused(self, StoragePressureError, service.submit, item)
        self.assertEqual(error["code"], "job_storage_low")
        self.assertIn("MB free", error["message"])
        self.assertIsNone(repository.replay(item))

    def test_failed_launch_names_the_recorded_job(self):
        from sandbox.application.job_service import JobService
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage
        temp = _tempdir(self)
        repository = JobRepository(temp / "registry.sqlite")

        def launcher(_descriptor):
            raise OSError(2, "private text")

        service = JobService(repository, JobStorage(temp, free_disk_reserve=0), None, launcher=launcher)
        item = JobSubmission("test", str(temp), "p", "local", "default", ("true",), 60,
                             SourceIdentity("source"), request_id="launch-1")
        error = _refused(self, RuntimeError, service.submit, item)
        self.assertEqual(error["code"], "supervisor_launch_failed")
        self.assertIn(repository.replay(item)["job_id"], error["message"])
        self.assertNotIn("private text", error["message"])

    def test_remote_home_and_host_key_failures(self):
        from sandbox.core import _remote
        answers = (
            (subprocess.CompletedProcess([], 3, "", "boom"), "remote_home_unresolved"),
            (subprocess.CompletedProcess([], 0, "banner\n/home/x\n", ""), "remote_home_invalid"),
            (subprocess.CompletedProcess([], 255, "", "Host key verification failed."),
             "remote_host_key_rejected"),
        )
        for answer, code in answers:
            with self.subTest(code), patch.object(_remote, "ssh_run", return_value=answer):
                error = _refused(self, (RuntimeError, ValueError), _remote._resolve_sandbox_home_over_ssh,
                                 {"ssh": "u@h"}, timeout=5, sleep=lambda _s: None)
                self.assertEqual(error["code"], code)

    def test_failed_push(self):
        from sandbox.core import _remote
        repo = _tempdir(self)
        for argv in (("init", "-q", "-b", "work"), ("add", "a"),
                     ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "one")):
            (repo / "a").write_text("a")
            run_test_process(["git", *argv], cwd=str(repo), capture_output=True, check=True)
        with patch.object(_remote, "_safe_remote_diagnostic", return_value="refused"):
            error = _refused(self, RuntimeError, _remote.push_commits,
                             {"ssh": "u@127.0.0.1", "ssh_port": 1}, str(repo),
                             str(repo / "absent.git"), "work")
        self.assertEqual(error["code"], "remote_push_failed")
        self.assertTrue(error["message"].startswith("git push to remote failed: "))

    def test_unmeasured_and_unknown_materialization(self):
        from sandbox.core.remote_materialization import (
            RemoteMaterializationLease, RemoteMaterializationUnknown)
        operation = "a" * 32

        def transport(_remote, command, **_kwargs):
            words = shlex.split(command)
            return subprocess.CompletedProcess([], 0, json.dumps({
                "schema_version": 1, "operation_id": operation, "step": 1, "state": "complete",
                "intent_digest": words[-1], "exit_code": 1}), "")

        lease = RemoteMaterializationLease({}, "/srv/work/app", transport, operation_id=operation)
        self.assertEqual(_refused(self, RuntimeError, lease.measure, "/srv/work/app")["code"],
                         "remote_source_measure_failed")
        unknown = cli_errors.describe(RemoteMaterializationUnknown(operation))
        self.assertEqual(unknown["code"], "remote_materialization_unknown")
        self.assertIn("unknown", unknown["message"])
        self.assertIn(operation, unknown["message"])

    def test_tailscale_ssh_timeout(self):
        from sandbox.commands import remote
        url = "https://login.tailscale.com/a/synthetic"
        prompt = f"# Tailscale SSH requires an additional check.\n# visit: {url}\n"
        for stderr, code in ((prompt.encode(), "tailscale_ssh_check_required"), (b"", "remote_ssh_timeout")):
            expired = subprocess.TimeoutExpired(["ssh", "u@private-host"], 15, stderr=stderr)
            with self.subTest(code), patch.object(remote.sr, "ssh_run", side_effect=expired):
                error = _refused(self, Refusal, remote._tailscale_ssh_enabled, {"ssh": "u@h"})
                self.assertEqual(error["code"], code)
                self.assertNotIn(url, error["message"])
                self.assertNotIn("private-host", error["message"])
                changed = _refused(self, Refusal, remote._tailscale_ssh_run, {"ssh": "u@h"},
                                   "set", timeout=30, changes=True)
                self.assertIn("unknown", changed["message"])

    def test_ssh_output_that_is_not_utf8_is_kept(self):
        from sandbox.core import _remote
        program = "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe end')"
        with patch.object(_remote, "ssh_command_args", return_value=[sys.executable, "-c", program]):
            result = _remote.ssh_process({"ssh": "u@h"}, "true", timeout=20)
        self.assertTrue(result.stdout.startswith("ok ") and result.stdout.endswith(" end"), result.stdout)

    def test_project_outside_the_allowed_roots(self):
        import sandbox_core
        with patch.object(sandbox_core, "_is_allowed", return_value=False):
            error = _refused(self, sandbox_core.ConfigError, sandbox_core.find_project_root, _tempdir(self))
        self.assertEqual(error["code"], "project_path_not_allowed")
        self.assertIn("SANDBOX_PROJECT_ROOTS", error["message"])


class OversizedSubmissionTests(unittest.TestCase):
    def submission(self, argv):
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        return JobSubmission("test", "/absent/project", "p", "remote", "default", tuple(argv), 60,
                             SourceIdentity("source"), remote_name="vps", request_id="big-1")

    def transport(self, **kwargs):
        from sandbox.transports.remote_jobs import RemoteJobTransport
        values = dict(deploy=lambda *a, **k: self.fail("must not upload"),
                      ssh_run=lambda *a, **k: self.fail("must not call the server"),
                      remote_lookup=lambda _name: self.fail("must not look up the server"),
                      remote_sb_path=lambda _remote: "/srv/sandbox/sb-src/sb")
        return RemoteJobTransport(**{**values, **kwargs})

    def assert_definite(self, exc, code):
        payload = exc.to_payload(remote="vps", operation="exec")
        self.assertEqual((payload["code"], payload["status"], payload["acceptance"], payload["retryable"]),
                         (code, "refused", "not_accepted", False))
        self.assertTrue(exc.server_cli_not_submitted)
        from sandbox.hosting.server_cli_dispatch import report_dispatch_failure
        # An earlier command under the caller's own request id may have been accepted.
        for fresh, acceptance in ((True, "not_accepted"), (False, "unknown")):
            out = StringIO()
            with redirect_stdout(out), self.assertRaises(SystemExit):
                report_dispatch_failure(SimpleNamespace(json=True, request_id="own-1"), exc, fresh=fresh)
            sent = json.loads(out.getvalue())
            self.assertEqual((sent["code"], sent["acceptance"], sent["submitted"]), (code, acceptance, False))
            self.assertIn("Cause: ", sent["error"])

    def test_oversized_command_is_refused_before_the_upload(self):
        from sandbox.transports.remote_jobs import RemoteJobRefused
        big = self.submission(["sh", "-c", "x" * 70_000])
        for call in (lambda: self.transport().submit(big), lambda: self.transport().submit_many([big])):
            with self.assertRaises(RemoteJobRefused) as caught:
                call()
            self.assert_definite(caught.exception, "job_submission_too_large")

    def test_a_declared_file_that_was_not_kept_is_typed(self):
        from sandbox.jobs.artifacts import require_available
        row = {"declared_path": "a.png", "status": "missing", "reason": "artifact does not exist"}
        self.assertEqual(_refused(self, RuntimeError, require_available, row)["code"], "artifact_unavailable")

    def test_ledger_limits_are_typed(self):
        from sandbox.jobs.registry import _bounded_argv
        for argv in (["x"] * 300, ["x" * 70_000]):
            self.assertEqual(_refused(self, ValueError, _bounded_argv, argv)["code"],
                             "job_submission_too_large")

    def answer(self, returncode, payload):
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        transport = self.transport(ssh_run=lambda *a, **k: subprocess.CompletedProcess(
            [], returncode, json.dumps(payload), ""))
        with self.assertRaises(RemoteJobTransportError) as caught:
            transport._submit_deployed({"ssh": "u@h"}, None, self.submission(["true"]))
        return caught.exception

    def test_a_refusal_by_the_server_keeps_its_message_and_an_unknown_acceptance(self):
        for returncode, code in ((255, "job_storage_low"), (1, "job_storage_low"),
                                 (1, "supervisor_launch_failed"), (1, "internal_error")):
            with self.subTest(code=code, returncode=returncode):
                exc = self.answer(returncode, {"ok": False, "code": code,
                                               "error": {"code": code, "message": "free some disk"}})
                self.assertIn("free some disk", str(exc))
                self.assertEqual(exc.detail["acceptance"], "unknown")
                self.assertEqual(exc.to_payload(remote="vps", operation="exec")["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
