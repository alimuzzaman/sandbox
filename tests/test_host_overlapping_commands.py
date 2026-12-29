"""Two `sb host` server commands at the same moment, over the real submission path.

Only the wire is replaced. The dispatcher, the job transport, the server's
``job-start`` handler, the job registry, the scheduler's sharing rule and the
rule that refuses a workspace an admitted job owns are the real ones. A job
stays running until the test ends it.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application.job_service import JobService
from sandbox.application.server_cli import CONTRACT as SERVER_CLI
from sandbox.application.target_service import TargetService
from sandbox.commands import jobs_runtime
from sandbox.hosting import server_cli_dispatch as dispatch
from sandbox.jobs.acceptance import CONTRACT as RECEIPT
from sandbox.jobs.models import Lifecycle
from sandbox.jobs.registry import JobRepository, read_checkout_admissions
from sandbox.jobs.scheduler import JobScheduler, WorkspaceBusy
from sandbox.workspaces import staged_source

TARGET, MARKER, REVISION = "c" * 24, "a" * 24, "b" * 24
RECORD = {"joined": True, "provisioned": True, "control_transport": "tailscale", "ssh": "deploy@box",
          "mcp_service": {"ownership_marker": MARKER, "runtime_revision": REVISION}}
CAPABILITY = {"ok": True, "schema_version": 1, "target_identity": TARGET, "ownership_marker": MARKER,
              "runtime_revision": REVISION, "capabilities": [SERVER_CLI, RECEIPT, "job.source-content.v1"],
              "target_metadata": {}}


class Server:
    """The far side of SSH: a Sandbox home, a job registry and a scheduler."""

    def __init__(self, home: Path):
        self.home = home
        self.database = home / "jobs.sqlite"
        self.repository = JobRepository(self.database)
        self.scheduler = JobScheduler(self.repository, max_parallel=8, min_free_memory_mb=0, min_free_disk_mb=0)
        self.deployed = home / "deploy-src" / "project"
        self.deployed.mkdir(parents=True)
        self.uploads = 0

    def upload(self, *_args, **_kwargs):
        self.uploads += 1
        return {"target_path": str(self.deployed), "identity": "sha256:source", "commit": "d" * 40,
                "dirty": False, "dirty_digest": "", "content_digest": "sha256:" + "e" * 64}

    def ssh(self, _record, command, **_kwargs):
        done = lambda payload, code=0: subprocess.CompletedProcess([], code, json.dumps(payload), "")  # noqa: E731
        if "job-capabilities" in command:
            return done(CAPABILITY)
        if "job-start" in command:
            folder, _, start = command.rpartition("; ")
            if folder:
                subprocess.run(["sh", "-c", folder], check=True)
            return done(self.job_start(shlex.split(start)[2:]))
        workspace = Path(staged_source.workspace_path(str(self.deployed), "server-cli"))
        live = read_checkout_admissions(self.database, workspace)
        if live:
            return done({"ok": False, "code": "workspace_materialization_busy", "error": "busy", "detail": {
                "busy_cause": "active_job_owns_workspace", "holder_job_id": live[0]["job_id"]}}, 1)
        workspace.mkdir(exist_ok=True)
        return done({"ok": True})

    def job_start(self, argv):
        parser = argparse.ArgumentParser()
        jobs_runtime.configure_start_parser(parser)
        targets = TargetService(config_loader=lambda path: {"root": path}, remote_lookup=lambda _name: None)
        out = io.StringIO()
        with patch("sandbox.application.server_cli.capabilities", return_value=CAPABILITY), \
                patch("sandbox.application.server_cli.fixed_argv", side_effect=lambda argv: ("true", *argv)), \
                patch.object(jobs_runtime, "durable_job_dependencies",
                             return_value={"target_service": targets, "job_service": self}), \
                contextlib.redirect_stdout(out):
            jobs_runtime.cmd_job_start(None, parser.parse_args(argv))
        return json.loads(out.getvalue())

    def submit(self, submission):
        row, replay = self.repository.accept(submission)
        if not replay:
            try:
                self.scheduler.acquire(row)
                self.repository.transition(row["job_id"], Lifecycle.RUNNING)
            except WorkspaceBusy as busy:
                self.repository.transition(row["job_id"], Lifecycle.QUEUED, queue_reason=busy.queue_reason)
        return JobService._accepted(self.repository.get(row["job_id"]), replay=replay)

    def finish(self, job_id):
        self.repository.transition(job_id, Lifecycle.SUCCEEDED, exit_code=0)
        self.scheduler.release(job_id)


class OverlappingCommandTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.server = Server(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        self.addCleanup(self.server.repository.close)
        self.enterContext(contextlib.chdir(self.folder))
        remote = "sandbox.core._remote."
        for target, value in (
                (remote + "get_remote", RECORD), (remote + "remote_sb_path", f"{self.server.home}/sb-src/sb"),
                ("sandbox.resources.context.authenticated_target_identity", {"target_identity": TARGET}),
                ("sandbox.application.server_cli_source_repair.dispatch_if_selected", False),
                ("sandbox.commands.host_stack.dispatched_down_owner", [])):
            self.enterContext(patch(target, return_value=value))
        self.enterContext(patch(remote + "deploy_exact_working_tree", side_effect=self.server.upload))
        self.enterContext(patch(remote + "ssh_run", side_effect=self.server.ssh))
        self.enterContext(patch("sandbox.core._paths.RUNTIME_DIR", str(self.folder / "runtime")))
        # Status now waits for an answer. These jobs deliberately stay live,
        # so simulate the end of the observation budget after admission.
        def pending(job_id, **_options):
            self.assertEqual(self.server.repository.get(job_id)["lifecycle"], "running")
            return {"ok": False, "status": "pending", "resume_cmd": f"sb job-status {job_id} --remote box"}
        observer = SimpleNamespace(remote="box", observe=pending, last_state=None)
        self.enterContext(patch("sandbox.hosting.host_wait._observer", return_value=(observer, None)))

    def checkout(self):
        from tests.subprocess_support import run_test_process
        for argv in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q",
                                      "--allow-empty", "--no-gpg-sign", "-m", "x"]):
            run_test_process(["git", *argv], check=True, capture_output=True,
                             env={"HOME": str(self.folder)})

    def run_host(self, *words, **fields):
        """``sb host WORDS``: the JSON it prints and its exit status."""
        action, sub = words[0], (words[1] if len(words) > 1 else None)
        args = SimpleNamespace(**{
            "action": action, "image_action": sub, "stack_action": sub, "remote": "box", "project_dir": None,
            "template": None, "json": True, "request_id": None, "confirm": False, "plan": False, "here": False,
            "all": False, "_server_cli_argv": ("host", *words, "--remote", "box", "--json"), **fields})
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                dispatch.dispatch_host_if_selected(args)
            except SystemExit as stop:
                code = stop.code
        return json.loads(out.getvalue()), code

    def lifecycle(self, receipt):
        return self.server.repository.get(receipt["job_id"])["lifecycle"]

    def test_commands_without_a_source_all_run_at_the_same_time(self):
        long, code = self.run_host("destroy", target="p/e", confirm=True)
        self.assertEqual((code, self.lifecycle(long)), (0, "running"))
        for label, words, fields in (
                ("a read", ("status",), {"target": "p/one"}), ("the same read", ("status",), {"target": "p/one"}),
                ("the name list", ("tailnet-name", "renew"), {"server_held": True}),
                ("a second change", ("stack", "down"), {"name": "two", "confirm": True})):
            with self.subTest(label):
                receipt, code = self.run_host(*words, **fields)
                self.assertEqual(code, 75 if words == ("status",) else 0, receipt)
                self.assertEqual(self.lifecycle(receipt), "running")
        self.assertEqual(self.lifecycle(long), "running")
        self.assertEqual(self.server.uploads, 0)

    def test_a_repeated_request_id_is_the_same_job(self):
        first, _ = self.run_host("status", target="p/one", request_id="mine")
        again, code = self.run_host("status", target="p/one", request_id="mine")
        self.assertEqual((code, again["job_id"], again["idempotent_replay"]), (75, first["job_id"], True))

    def test_a_busy_checkout_copy_is_not_submitted_and_names_the_job(self):
        self.checkout()
        (self.folder / "sandbox.hosting.yml").write_text("project: p\nenvironments: {one: {}, two: {}}\n")
        first, _ = self.run_host("status", target="p/one")
        refused, code = self.run_host("status", target="p/two")
        self.assertEqual((code, refused["code"], refused["acceptance"], refused["holder_job_id"]),
                         (1, "workspace_busy", "not_accepted", first["job_id"]))
        self.assertTrue(refused["error"].startswith("Not submitted: job " + first["job_id"]), refused["error"])
        self.assertIn("retry", refused["error"])
        self.assertNotIn("job_id", refused)  # That job is another request's.
        # An id the caller chose may already belong to an accepted job.
        reused, _ = self.run_host("status", target="p/two", request_id="mine")
        self.assertEqual(reused["acceptance"], "unknown")
        self.server.finish(first["job_id"])
        retried, code = self.run_host("status", target="p/two")
        self.assertEqual((code, self.lifecycle(retried)), (75, "running"))

    def test_a_server_that_cannot_create_the_folder_ran_nothing(self):
        real = self.server.ssh
        with patch("sandbox.core._remote.ssh_run", side_effect=lambda record, command, **options: (
                subprocess.CompletedProcess([], 97, "", "mkdir: no space") if "job-start" in command
                else real(record, command, **options))):
            refused, code = self.run_host("status", target="p/one")
        self.assertEqual((code, refused["acceptance"]), (1, "not_accepted"))
        self.assertTrue(refused["error"].startswith("Not submitted: the server could not create its folder"),
                        refused["error"])
        self.assertIn("runtime/hosting/here", refused["error"])
        self.assertNotIn("source deployment", refused["error"])

    def test_a_failed_copy_on_the_server_is_not_called_an_upload_failure(self):
        self.checkout()
        real = self.server.ssh

        def ssh(record, command, **options):
            if "job-capabilities" in command or "job-start" in command:
                return real(record, command, **options)
            return subprocess.CompletedProcess([], 1, "", "cp: secret-path: No space left")
        with patch("sandbox.core._remote.ssh_run", side_effect=ssh):
            refused, code = self.run_host("destroy", target="p/e", confirm=True)
        self.assertEqual((code, refused["acceptance"], self.server.uploads), (1, "not_accepted", 1))
        self.assertTrue(refused["error"].startswith(
            "Not submitted: the server could not copy the source into the job's folder"), refused["error"])
        self.assertNotIn("source deployment", refused["error"])
        self.assertNotIn("--project-dir", refused["error"])
        self.assertNotIn("secret-path", refused["error"])


if __name__ == "__main__":
    unittest.main()
