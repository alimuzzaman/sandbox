"""job-start --remote with a project directory that has no Git commit.

It used to print a RuntimeError traceback from current_branch(), after the
deploy repo had already been created on the remote.
"""

from __future__ import annotations

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from sandbox import cli
from sandbox.core import _remote
from sandbox.jobs.models import ResolvedTarget
from sandbox.transports.remote_jobs import ACCEPTANCE_CONTRACT


class NonGitRemoteSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "plain-folder"
        self.root.mkdir()
        (self.root / "notes.txt").write_text("not a repository\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_current_branch_raises_a_typed_refusal(self):
        with self.assertRaises(_remote.SourceNotGitCheckout) as raised:
            _remote.current_branch(self.root, allow_detached=True)
        self.assertIsInstance(raised.exception, RuntimeError)
        with self.assertRaises(_remote.SourceNotGitCheckout):
            _remote.current_branch(self.root / "missing", allow_detached=True)

    def test_deploy_refuses_before_any_remote_operation(self):
        with patch.object(_remote, "remote_network_capacity_admission") as capacity, \
                patch.object(_remote, "ensure_deploy_repo") as ensure_repo, \
                patch.object(_remote, "push_commits") as push:
            with self.assertRaises(_remote.SourceNotGitCheckout):
                _remote.deploy_exact_working_tree({"host": "example"}, self.root, remote_name="example")
        capacity.assert_not_called()
        ensure_repo.assert_not_called()
        push.assert_not_called()

    def test_cli_renders_a_clean_refusal_envelope(self):
        target = ResolvedTarget(
            str(self.root), "remote", "qa-host", "default", "qa",
            {"identity": "test:non-git"},
        )
        remote = {"provisioned": True, "capabilities": [
            "job.exec", "job.execution-policy.v1", ACCEPTANCE_CONTRACT,
            "job.source-content.v1",
        ]}
        target_service = Mock()
        target_service.resolve.return_value = target
        argv = ["sb", "job-start", "--remote", "qa-host", "--project-dir", str(self.root),
                "--json", "--", "true"]
        out = io.StringIO()
        with (
            patch.object(cli.sys, "argv", argv),
            patch("sandbox.controller_update.hook.maybe_auto_update"),
            patch("sandbox.commands.jobs_runtime.durable_job_dependencies",
                  return_value={"target_service": target_service}),
            patch.object(_remote, "get_remote", return_value=remote),
            patch("sandbox.readiness.gate.require_ready"),
            patch.object(_remote, "ssh_run") as ssh_run,
            redirect_stdout(out),
            self.assertRaises(SystemExit) as exit_,
        ):
            cli.main()
        ssh_run.assert_not_called()
        self.assertEqual(exit_.exception.code, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["code"], "source_not_git_checkout")
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["retryable"])
        self.assertIn("git init", payload["hint"])
        # job-start refuses before target resolution and names the supplied
        # directory (tests/test_cli_error_contracts.py owns that envelope).
        self.assertEqual(payload["project_dir"], str(self.root))
        self.assertEqual(payload["bytes_transferred"], 0)

    def test_local_commands_keep_the_original_error(self):
        args = argparse.Namespace(remote=None, cmd="deploy", json=False)
        exc = _remote.SourceNotGitCheckout("x")
        self.assertIsNone(cli._transient_remote_error(exc, args))


if __name__ == "__main__":
    unittest.main()
