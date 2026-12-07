"""Feedback 96906b42 / 06761cfd: remote ``workspace list`` outlived its SSH budget.

On xspeed-dev the controller holds about 3,400 legacy workspace leaves and
38,000 job rows. ``correlate`` compared every leaf with every job row, so one
``workspace list`` made over a hundred million comparisons, twice (the on-disk
inventory listed again), and the 60 second SSH call to it timed out. These
tests pin the linear correlation, its equivalence with ``correlate``, and the
structured timeout the transport now reports.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import random
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox.application import workspace_service as workspace_service_module
from sandbox.application.workspace_service import WorkspaceService
from sandbox.commands import workspaces as workspace_commands
from sandbox.transports.remote_workspaces import (
    RemoteWorkspaceError,
    RemoteWorkspaceTransport,
)
from sandbox.workspaces import WorkspaceRepository
from sandbox.workspaces import migration as migration_module
from sandbox.workspaces import repository as repository_module
from sandbox.workspaces.migration import correlate, scan_legacy


def _short(root: str) -> str:
    return hashlib.sha256(root.encode()).hexdigest()[:12]


def _write_leaf(legacy: Path, namespace: str, label: str, identity: str) -> None:
    leaf = legacy / namespace / label
    leaf.mkdir(parents=True, exist_ok=True)
    (leaf / "workspace.json").write_text(json.dumps({
        "label": label,
        "mode": "persistent",
        "namespace": namespace.replace("-", ":", 1),
        "path": str(leaf),
        "project_identity": identity,
        "target": "local",
        "workspace_id": "ws_" + hashlib.sha256(str(leaf).encode()).hexdigest()[:32],
    }))


def _job_rows(roots: list[str], labels: list[str], count: int, seed: int = 7):
    """Rows shaped like ``read_resource_index`` output (no submission blobs)."""
    rng = random.Random(seed)
    rows = []
    for index in range(count):
        root = roots[index % len(roots)]
        # Every fifth root is claimed by two identities so conflicts occur.
        identity = (f"project:{_short(root)}" if index % 5 or len(roots) < 5
                    else f"project:other-{rng.randrange(2)}")
        rows.append({
            "job_id": f"job_{index:06d}",
            "project_root": root,
            "project_identity": identity,
            "target_kind": "local",
            "remote_name": None,
            "lifecycle": "succeeded",
            "workspace_id": None,
            "workspace_label": labels[index % len(labels)],
            "workspace_mode": "persistent",
            "cleanup_policy": "retain",
            "cleanup_state": "completed",
            "finished_at": "2026-12-01T00:00:00Z",
        })
    return rows


class CorrelateIndexedEquivalenceTests(unittest.TestCase):
    """The indexed form must decide exactly what ``correlate`` decides."""

    def test_matches_correlate_for_every_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            legacy = Path(temp) / "legacy"
            roots = [f"/srv/project-{index}" for index in range(30)]
            labels = ["default", "ci-1", "lint"]
            for root in roots:
                for label in labels[:2]:
                    _write_leaf(legacy, f"local-{_short(root)}", label,
                                f"project:{_short(root)}")
            # A leaf no job ever touched stays unresolved.
            _write_leaf(legacy, "local-000000000000", "default", "project:none")
            # A malformed leaf stays invalid.
            broken = legacy / "local-ffffffffffff" / "default"
            broken.mkdir(parents=True)
            (broken / "workspace.json").write_text("{not json")
            rows = _job_rows(roots, labels, 2_000)
            # Colon-form evidence must still match the dash-form directory.
            rows.append({"project_identity": "project:colon",
                         "namespace": f"local:{_short(roots[3])}", "label": "lint"})
            _write_leaf(legacy, f"local-{_short(roots[3])}", "lint", "project:colon")
            repository = WorkspaceRepository(
                Path(temp) / "index" / "workspaces" / "index.sqlite3", legacy)
            records = repository._records_with_findings(scan_legacy(legacy))
            evidence = migration_module.normalize_evidence({"jobs": rows})
            scopes = [None, f"project:{_short(roots[1])}", "project:colon", "project:absent"]
            statuses = set()
            for scope in scopes:
                expected = correlate(records, evidence, project_identity=scope)
                actual = repository_module._correlate_indexed(
                    records, {"jobs": rows}, project_identity=scope)
                self.assertEqual(actual, expected, scope)
                statuses.update(item.status for item in actual)
            self.assertTrue({"adoptable", "conflict", "unresolved", "invalid",
                             "excluded"} <= statuses, statuses)


class WorkspaceListScaleTests(unittest.TestCase):
    """A large controller lists in well under a second."""

    LEAVES_PER_LABEL = 400
    JOB_ROWS = 40_000
    INDEXED = 150

    def test_list_is_linear_in_legacy_leaves_and_job_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            legacy = base / "runtime" / "jobs" / "workspaces"
            roots = [f"/srv/project-{index}" for index in range(self.LEAVES_PER_LABEL)]
            labels = ["default", "ci-1"]
            for root in roots:
                for label in labels:
                    _write_leaf(legacy, f"local-{_short(root)}", label,
                                f"project:{_short(root)}")
            rows = _job_rows(roots, labels, self.JOB_ROWS)
            # Terminal job rows are evidence only; their blobs are never read.
            reads = []

            def job_index():
                reads.append(1)
                return {"jobs": rows, "artifacts": []}

            repository = WorkspaceRepository(
                base / "runtime" / "workspaces" / "index.sqlite3", legacy,
                job_index_reader=job_index)
            identity = f"project:{_short(roots[1])}"
            for index in range(self.INDEXED):
                record = repository.register(
                    identity if index % 3 == 0 else f"project:bulk-{index}",
                    f"idx-{index}", namespace=f"durable-{index:04d}",
                    aliases=(f"legacy:durable-{index:04d}:idx-{index}",))
                repository.bind_resource(record.workspace_id, "runtime_instance",
                                         f"instance-{index}")
            deploy_root = base / "deploy-src"
            for index in range(40):
                deep = deploy_root / f"checkout-{index}"
                for depth in range(4):
                    deep = deep / f"level-{depth}"
                deep.mkdir(parents=True)
                (deep / "file.txt").write_text("x")
            service = WorkspaceService(
                target_service=None, repository=repository,
                deployment_root=deploy_root)
            request = SimpleNamespace(
                project_identity=identity, workspace_id=None, remote=None,
                limit=50, active_only=False, measure_sizes=False)

            def no_walk(*_args, **_kwargs):
                raise AssertionError("list must not walk deployment trees by default")

            match_calls = []
            original_correlate = repository_module.correlate

            def counting_correlate(records, evidence=None, **kwargs):
                records = tuple(records)
                evidence = tuple(evidence or ())
                match_calls.append(len(records) * len(evidence))
                return original_correlate(records, evidence, **kwargs)

            with mock.patch.object(workspace_service_module, "_measure_tree", no_walk), \
                    mock.patch.object(repository_module, "correlate", counting_correlate):
                started = time.monotonic()
                payload = service.list(request)
                elapsed = time.monotonic() - started

            self.assertTrue(payload["ok"])
            self.assertLess(elapsed, 1.0, f"workspace list took {elapsed:.2f}s")
            # One evidence read per listing: the on-disk inventory no longer
            # repeats the legacy scan and its correlation.
            self.assertEqual(len(reads), 1)
            # Each leaf is correlated only against its own rows: at most a few
            # identities per leaf, never leaves x all job rows.
            self.assertEqual(len(match_calls), self.LEAVES_PER_LABEL * len(labels))
            self.assertLessEqual(max(match_calls), 2)
            self.assertLessEqual(len(payload["workspaces"]), 50)
            self.assertEqual(payload["on_disk"]["total"], 40)
            self.assertTrue(all(entry["size_reason"] == "not_measured"
                                for entry in payload["on_disk"]["entries"]))
            # Existing response keys are unchanged.
            self.assertEqual(
                set(payload),
                {"ok", "workspaces", "project_identity", "generation", "counts",
                 "index", "on_disk"} | ({"code", "recovery_command", "warning"}
                                        if payload["index"]["complete"] is False else set()))

    def test_indexed_rows_keep_aliases_and_bindings(self):
        with tempfile.TemporaryDirectory() as temp:
            repository = WorkspaceRepository(
                Path(temp) / "runtime" / "workspaces" / "index.sqlite3",
                Path(temp) / "legacy")
            first = repository.register("project:a", "one", namespace="ns-a",
                                        aliases=("alias-b", "alias-a"))
            repository.bind_resource(first.workspace_id, "runtime_instance", "z",
                                     metadata={"k": "v"})
            repository.bind_resource(first.workspace_id, "compose_project", "y")
            repository.register("project:b", "two", namespace="ns-b")
            listed = {item.workspace_id: item
                      for item in repository.list(None, include_legacy=False)}
            for workspace_id, item in listed.items():
                self.assertEqual(item, repository.get(workspace_id))
            self.assertEqual(listed[first.workspace_id].aliases, ("alias-a", "alias-b"))
            self.assertEqual(
                [(b["resource_type"], b["resource_id"], b["metadata"])
                 for b in listed[first.workspace_id].bindings],
                [("compose_project", "y", {}), ("runtime_instance", "z", {"k": "v"})])


class _Provisioned:
    @staticmethod
    def lookup(_name):
        return {"name": "xspeed-dev", "provisioned": True}


class RemoteWorkspaceTimeoutTests(unittest.TestCase):

    def _transport(self, error):
        def ssh_run(_remote, _command, timeout):
            raise error
        return RemoteWorkspaceTransport(
            remote_lookup=_Provisioned.lookup, ssh_run=ssh_run, timeout_seconds=60)

    def test_ssh_timeout_is_structured_and_retryable(self):
        expired = subprocess.TimeoutExpired(
            cmd=["ssh", "-o", "ControlPath=/secret/socket", "alim@host", "sb workspace list"],
            timeout=60)
        with self.assertRaises(RemoteWorkspaceError) as raised:
            self._transport(expired).list("xspeed-dev", project_identity="project:abc")
        error = raised.exception
        self.assertEqual(error.code, "workspace_remote_timeout")
        self.assertIs(error.retryable, True)
        self.assertEqual(error.timeout_seconds, 60)
        self.assertIn("./sb remote service status xspeed-dev", error.hint)
        self.assertIn("60s", error.message)
        self.assertIn("list", error.message)
        # The SSH argv (control path, user, host) is never echoed.
        self.assertNotIn("ControlPath", str(error))
        self.assertNotIn("alim@host", str(error))

    def test_builtin_timeout_error_is_also_a_timeout(self):
        with self.assertRaises(RemoteWorkspaceError) as raised:
            self._transport(TimeoutError("timed out")).destroy(
                "xspeed-dev", "ws_abc", confirm=True, project_identity="project:abc")
        self.assertEqual(raised.exception.code, "workspace_remote_timeout")
        self.assertIn("destroy", raised.exception.message)

    def test_other_runner_failures_keep_their_code(self):
        with self.assertRaises(RemoteWorkspaceError) as raised:
            self._transport(OSError("connection refused")).list("xspeed-dev")
        self.assertEqual(raised.exception.code, "workspace_remote_failed")
        self.assertIsNone(raised.exception.retryable)

    def test_cli_json_reports_timeout_code_and_hint(self):
        # The message keeps the timeout and hint for older readers; protocol 29
        # adds them as fields too.
        expired = subprocess.TimeoutExpired(cmd=["ssh", "host"], timeout=60)
        with self.assertRaises(RemoteWorkspaceError) as raised:
            self._transport(expired).list("xspeed-dev", project_identity="project:abc")
        service = mock.Mock()
        service.list.side_effect = raised.exception
        parser = argparse.ArgumentParser()
        workspace_commands.configure_parser(parser)
        args = parser.parse_args(["list", "--remote", "xspeed-dev", "--json"])
        output = io.StringIO()
        with mock.patch.object(workspace_commands, "durable_job_dependencies",
                               return_value={"workspace_service": service}), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
            workspace_commands.cmd_workspace({}, args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["ok"], False)
        self.assertEqual(set(payload["error"]),
                         {"code", "message", "retryable", "timeout_seconds", "hint"})
        self.assertEqual(payload["error"]["code"], "workspace_remote_timeout")
        self.assertIs(payload["error"]["retryable"], True)
        self.assertEqual(payload["error"]["timeout_seconds"], 60)
        self.assertIn("./sb remote service status xspeed-dev", payload["error"]["hint"])
        self.assertIn("within 60s", payload["error"]["message"])
        self.assertIn("retry the same command", payload["error"]["message"])
        self.assertIn("./sb remote service status xspeed-dev", payload["error"]["message"])

    def test_cli_json_other_errors_unchanged(self):
        service = mock.Mock()
        service.list.side_effect = RemoteWorkspaceError("workspace_remote_failed", "boom")
        parser = argparse.ArgumentParser()
        workspace_commands.configure_parser(parser)
        args = parser.parse_args(["list", "--remote", "xspeed-dev", "--json"])
        output = io.StringIO()
        with mock.patch.object(workspace_commands, "durable_job_dependencies",
                               return_value={"workspace_service": service}), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
            workspace_commands.cmd_workspace({}, args)
        self.assertEqual(set(json.loads(output.getvalue())["error"]), {"code", "message"})


if __name__ == "__main__":
    unittest.main()
