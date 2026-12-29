"""Disposable host-local acceptance coverage for durable runtime primitives.

Remote transport uses the same co-located `sb job-start` service, so these tests
exercise the execution-host behavior without requiring a credentialed VPS.
"""

import base64
import shutil
import sys
import tempfile
import time
import unittest
import json
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands.jobs_runtime import cmd_job_list
from sandbox.application.job_service import JobService
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage
from tests.subprocess_support import run_test_process


class DurableRuntimeAcceptanceTests(unittest.TestCase):
    def _run(self, argv):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        repo = JobRepository(Path(temp.name) / "registry.sqlite"); self.addCleanup(repo.close)
        service = JobService(repo, JobStorage(temp.name, free_disk_reserve=0), None)
        accepted = service.submit(JobSubmission("test", temp.name, "acceptance", "local", "acceptance",
            tuple(argv), 60, SourceIdentity("acceptance")))
        for _ in range(200):
            snapshot = service.get(accepted["job_id"])
            if snapshot["lifecycle"] in {"succeeded", "failed", "timed_out"}: break
            time.sleep(.03)
        self.assertEqual(snapshot["lifecycle"], "succeeded", snapshot)
        return service.read_output(accepted["job_id"])["data"]

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_node_unit_command_retains_output(self):
        self.assertEqual(self._run(["node", "-e", "console.log('node-unit-pass')"]), "node-unit-pass\n")

    @unittest.skipUnless(shutil.which("php"), "PHP is not installed")
    def test_php_unit_style_command_retains_output(self):
        self.assertEqual(self._run(["php", "-r", "echo 'php-unit-pass', PHP_EOL;"]), "php-unit-pass\n")

    def test_reused_workspace_keeps_exit_137_output_scoped_to_each_job(self):
        sb = Path(__file__).resolve().parents[1] / "sb"
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            project = home / "project"
            sandbox_home = home / "sandbox"
            project.mkdir()
            sandbox_home.mkdir()
            (sandbox_home / "sandbox.local.yml").write_text("controller:\n  local_runtime: none\n")
            environment = {"HOME": str(home), "SANDBOX_HOME": str(sandbox_home),
                           "SANDBOX_AUTO_UPDATE": "0", "GIT_CONFIG_NOSYSTEM": "1"}
            git = run_test_process(["git", "init", "--quiet"], cwd=project, env=environment,
                                   capture_output=True, text=True)
            self.assertEqual(git.returncode, 0, git.stderr)

            def cli(command, *argv, exit_status=0):
                result = run_test_process([sys.executable, str(sb), command, "--local", "--json", *argv],
                                          cwd=project, env=environment, capture_output=True, text=True)
                self.assertEqual(result.returncode, exit_status, (result.stdout, result.stderr))
                return json.loads(result.stdout)

            def stdout(job_id):
                page = cli("job-output", job_id, "--stream", "stdout", "--encoding", "base64")
                self.assertEqual((page["job_id"], page["stream"]), (job_id, "stdout"))
                return base64.b64decode(page["data"])

            jobs = {}
            for name, script, expected, code in (
                ("prior", "echo RUNMARK-prior", b"RUNMARK-prior\n", 0),
                ("silent", "exit 137", b"", 137),
                ("partial", "echo RUNMARK-current; exit 137", b"RUNMARK-current\n", 137),
            ):
                with self.subTest(name=name):
                    started = cli("job-start", "--kind", "runtime-exec", "--project-dir", str(project),
                                  "--workspace", "reused", "--timeout", "25", "--request-id", name,
                                  "--", "/bin/sh", "-c", script)
                    job_id = jobs[name] = started["job_id"]
                    cli("job-status", job_id, "--wait", "--max-seconds", "25", exit_status=1 if code else 0)
                    status = cli("job-status", job_id)
                    self.assertEqual(status["workspace_label"], "reused")
                    self.assertEqual(status["exit_code"], code)
                    self.assertEqual(status["termination_reason"], "process_killed" if code else None)
                    self.assertEqual(stdout(job_id), expected)

            self.assertEqual(len(set(jobs.values())), 3)
            self.assertEqual(stdout(jobs["prior"]), b"RUNMARK-prior\n")

    def test_3da039b4_local_acceptance_has_explicit_status_and_durable_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = JobRepository(Path(temp) / "registry.sqlite")
            self.addCleanup(repo.close)
            service = JobService(
                repo, JobStorage(temp, free_disk_reserve=0), None,
                launcher=lambda _descriptor: None,
            )
            accepted = service.submit(JobSubmission(
                "test", temp, "project:acceptance", "local", "acceptance",
                ("echo", "accepted"), 60,
                SourceIdentity("guide-resolved-source", "commit", "dirty"),
                cwd_relative=".",
            ))
            self.assertIs(accepted["ok"], True)
            self.assertEqual(accepted["status"], "accepted")
            self.assertTrue(accepted["job_id"])
            self.assertEqual(accepted["source"]["identity"], "guide-resolved-source")
            self.assertEqual(repo.submission_snapshot(accepted["job_id"])["source"]["identity"],
                             "guide-resolved-source")

    def test_b027d2ab_submission_snapshot_retains_checkout_and_cwd_after_caller_changes_directory(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as other:
            root = Path(temp)
            (root / "tests" / "fixtures").mkdir(parents=True)
            repo = JobRepository(root / "registry.sqlite")
            self.addCleanup(repo.close)
            service = JobService(
                repo, JobStorage(temp, free_disk_reserve=0), None,
                launcher=lambda _descriptor: None,
            )
            accepted = service.submit(JobSubmission(
                "test", str(root), "project:proof", "local", "proof",
                ("echo", "proof"), 60, SourceIdentity("proof-checkout"),
                cwd_relative="tests/fixtures",
            ))
            with chdir(other):
                snapshot = repo.submission_snapshot(accepted["job_id"])
            self.assertEqual(snapshot["project_root"], str(root))
            self.assertEqual(snapshot["cwd_relative"], "tests/fixtures")
            self.assertEqual(snapshot["source"]["identity"], "proof-checkout")

    def test_6bc4c6d5_job_list_keeps_the_top_level_jobs_envelope(self):
        rows = [{"job_id": "a" * 32, "lifecycle": "succeeded", "workspace_label": "proof"}]
        service = SimpleNamespace(list=lambda _query: rows)
        output = StringIO()
        args = SimpleNamespace(
            remote=None, project_dir=None, project_identity=None, workspace=None,
            active_only=False, limit=50, json=True,
        )
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies",
                   return_value={"job_service": service}), redirect_stdout(output):
            cmd_job_list(None, args)
        result = json.loads(output.getvalue())
        self.assertTrue(result["ok"])
        self.assertEqual(result["jobs"], rows)
        self.assertEqual(result["page"]["schema_version"], 2)
        self.assertFalse(result["page"]["has_more"])
