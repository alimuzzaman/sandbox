"""A server CLI source upload that fails before submission names a fixed next step.

Feedback 61a6d7f1 and dc3d739b: the refusal said only "(RuntimeError)" or
"(ValueError)". Feedback cb9654a8: job-start help did not say a remote job
needs a git checkout with a commit.
"""

from __future__ import annotations

import argparse
from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sandbox.application import server_cli as sdk
from sandbox.commands import host_stack
from sandbox.commands.jobs_runtime import configure_start_parser
from sandbox.hosting import server_cli_dispatch as dispatch

_SECRET = "token=sk-live-SECRET123"


def _git(root: Path, *argv: str) -> None:
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *argv],
                   cwd=str(root), check=True, capture_output=True, text=True)


class SourceFailureHintTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sdk, "server_cli_context_if_selected", return_value=None))
        self.enterContext(patch.object(host_stack, "resolve_ref",
                                       side_effect=AssertionError("plan resolves no stack ref")))
        self.enterContext(patch("sandbox.core._remote.get_remote",
                                return_value={"joined": True, "control_transport": "tailscale"}))

    def _root(self, kind: str) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        if kind in {"no_commit", "committed"}:
            _git(root, "init", "-q")
        if kind == "committed":
            (root / "README").write_text("fixture\n")
            _git(root, "add", "README")
            _git(root, "commit", "-q", "-m", "fixture")
        return root

    def _refuse(self, root: Path, error: BaseException) -> tuple[dict, str]:
        error.server_cli_not_submitted = True
        args = Namespace(action="plan", image_action=None, confirm=False, plan=False, remote="box",
                         project_dir=str(root), template=None, request_id=None, timeout=None, json=True,
                         _server_cli_argv=("host", "plan", "--remote", "box", "--project-dir", str(root)))
        output = io.StringIO()
        with patch.object(sdk, "dispatch_server_cli", side_effect=error), \
                redirect_stdout(output), self.assertRaises(SystemExit) as caught:
            dispatch.dispatch_host_if_selected(args)
        self.assertEqual(caught.exception.code, 1)
        text = output.getvalue()
        self.assertEqual(len(text.splitlines()), 1)
        payload = json.loads(text)
        self.assertEqual(payload["acceptance"], "not_accepted")
        self.assertTrue(payload["error"].startswith(
            "Not submitted: source deployment failed before the job submission ("
            + type(error).__name__ + ")."))
        self.assertNotIn(_SECRET, text)
        self.assertNotIn(str(root), text)
        return payload, text

    def test_non_git_directory_names_the_checkout_and_the_fix(self):
        from sandbox.core._remote import SourceNotGitCheckout
        from sandbox.transports.remote_jobs import RemoteJobSourceNotGitCheckout
        root = self._root("plain")
        # The core refusal, an older client's bare RuntimeError, and the typed
        # transport refusal (which keeps its own code).
        cases = ((SourceNotGitCheckout(root), "server_cli_source_unavailable"),
                 (RuntimeError(f"git diff failed in {root}: {_SECRET}"), "server_cli_source_unavailable"),
                 (RemoteJobSourceNotGitCheckout(f"{root} {_SECRET}"), "source_not_git_checkout"))
        for error, code in cases:
            with self.subTest(error=type(error).__name__):
                payload, _ = self._refuse(root, error)
                self.assertEqual(payload["code"], code)
                self.assertIn("not a git checkout", payload["error"])
                self.assertIn("--project-dir <git-repo>", payload["error"])

    def test_checkout_without_a_commit_asks_for_one(self):
        root = self._root("no_commit")
        for error in (ValueError("source_ref could not be resolved to a full commit " + _SECRET),
                      RuntimeError(f"could not resolve the committed source tree {root}")):
            with self.subTest(error=type(error).__name__):
                payload, _ = self._refuse(root, error)
                self.assertEqual(payload["code"], "server_cli_source_unavailable")
                self.assertIn("no commit (no valid HEAD)", payload["error"])

    def test_known_deploy_failures_in_a_committed_checkout_get_their_closed_hint(self):
        root = self._root("committed")
        cases = (
            (ValueError("dirty deployment identity contains an unsafe path"), "cannot be uploaded"),
            (ValueError("dirty deployment identity exceeds the byte limit"), "cannot be uploaded"),
            (ValueError("source_ref could not be resolved to a full commit"), "check --ref"),
            (RuntimeError(f"git push to remote failed: {_SECRET} {root}"), "sb remote readiness"),
            (RuntimeError("could not resolve the committed source tree"), "no commit (no valid HEAD)"),
        )
        for error, expected in cases:
            with self.subTest(message=str(error)[:40]):
                payload, _ = self._refuse(root, error)
                self.assertEqual(payload["code"], "server_cli_source_unavailable")
                self.assertIn(expected, payload["error"])

    def test_unknown_failure_degrades_to_fixed_redacted_text(self):
        root = self._root("committed")
        for error in (RuntimeError(f"{_SECRET} at {root}"), OSError(f"{root}/.env {_SECRET}"),
                      ValueError(f"dirty deployment identityX {_SECRET}")):
            with self.subTest(error=type(error).__name__):
                payload, _ = self._refuse(root, error)
                self.assertEqual(payload["code"], "server_cli_source_unavailable")
                self.assertTrue(payload["error"].endswith(dispatch._SOURCE_HINT_GENERIC))

    def test_admission_refusal_keeps_its_own_envelope_without_a_probe_hint(self):
        from sandbox.transports.remote_jobs import RemoteJobAdmissionError
        root = self._root("plain")
        capacity = RemoteJobAdmissionError({"code": "docker_network_capacity_exhausted"})
        payload, _ = self._refuse(root, capacity)
        self.assertEqual(payload["code"], capacity.to_payload()["code"])
        self.assertEqual(payload["error"], "Not submitted: source deployment failed before the job "
                                           "submission (RemoteJobAdmissionError).")


class JobStartHelpTests(unittest.TestCase):
    def test_job_start_help_states_the_remote_git_checkout_requirement(self):
        parser = argparse.ArgumentParser(prog="sb job-start")
        configure_start_parser(parser)
        text = " ".join(parser.format_help().split())
        self.assertIn("git checkout with at least one commit", text)
        self.assertIn("--project-dir <git-repo>", text)


if __name__ == "__main__":
    unittest.main()
