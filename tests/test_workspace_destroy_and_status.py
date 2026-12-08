"""Regressions for remote label resolution, destroyed status and retained checkouts.

Incidents ea7908c6 and 12bf73c1 (2026-12-07): a single workspace was refused
as ``workspace_identity_ambiguous``; ``workspace status`` printed ``ok`` for a
destroyed workspace; and ``checkout_retained`` named no removal path.
"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application.context import _remote_workspace_control
from sandbox.application.workspace_service import WorkspaceService
from sandbox.commands.workspaces import cmd_workspace
from sandbox.jobs.models import ResolvedTarget, TargetRequest
from sandbox.jobs.storage import JobStorage
from sandbox.workspaces.guidance import lifecycle_lines

_TARGET = SimpleNamespace(remote_name="vps", project_root="/project",
                          workspace_label="rev-head",
                          sources={"identity": "project-id"})
_REQUEST = SimpleNamespace(project_identity="project-id", workspace_id=None,
                           migration_plan_id=None, confirm=True)


def _record(workspace_id, **extra):
    return {"label": "rev-head", "workspace_id": workspace_id, "status": "ready",
            "source": "job-reference", "lifecycle": "ready",
            "namespace": "project-abc", "aliases": [], **extra}


class _LocalTarget:
    def resolve(self, request):
        return ResolvedTarget("/p", "local", None, request.workspace or "default",
                              "local:test", {"identity": "project:test"})


class RemoteLabelResolutionTests(unittest.TestCase):
    def _run(self, action, listings, **transport):
        calls = []

        def listing(_self, _remote, **kwargs):
            calls.append(kwargs)
            return listings[min(len(calls), len(listings)) - 1]

        patches = [
            patch("sandbox.core._remote.get_remote", return_value={"provisioned": True}),
            patch("sandbox.transports.remote_workspaces.RemoteWorkspaceTransport.list",
                  autospec=True, side_effect=listing),
        ]
        for name, value in transport.items():
            patches.append(patch(
                f"sandbox.transports.remote_workspaces.RemoteWorkspaceTransport.{name}",
                return_value=value))
        mocks = [item.start() for item in patches]
        try:
            result = _remote_workspace_control(_TARGET, action, _REQUEST)
        finally:
            for item in patches:
                item.stop()
        return result, calls, mocks[2:]

    def test_record_and_its_own_legacy_leaf_resolve_to_one_workspace(self):
        listing = {"ok": True, "workspaces": [
            _record("ws_index", aliases=["legacy:project-abc:rev-head"]),
            # The workspace.json leaf the index record owns, listed again.
            _record("ws_leaf", status="adoptable", source="legacy", created_at=None),
        ]}
        result, _calls, (destroy,) = self._run(
            "destroy", [listing], destroy={"ok": True, "destroyed": True})
        self.assertTrue(result["ok"])
        self.assertEqual(destroy.call_args.args[1], "ws_index")

    def test_same_workspace_listed_twice_is_not_ambiguous(self):
        listing = {"ok": True, "workspaces": [
            _record("ws_same"),
            _record("ws_same", status="unresolved", source="legacy"),
        ]}
        result, _calls, (destroy,) = self._run(
            "destroy", [listing], destroy={"ok": True, "destroyed": True})
        self.assertTrue(result["ok"])
        self.assertEqual(destroy.call_args.args[1], "ws_same")

    def test_genuine_ambiguity_names_every_workspace_id(self):
        listing = {"ok": True, "workspaces": [
            _record("ws_one"), _record("ws_two", namespace="project-def")]}
        result, _calls, _mocks = self._run("destroy", [listing])
        self.assertEqual(result["code"], "workspace_identity_ambiguous")
        self.assertEqual(result["workspace_ids"], ["ws_one", "ws_two"])
        for field in ("error", "next_step"):
            self.assertIn("ws_one", result[field])
            self.assertIn("ws_two", result[field])
        self.assertIn("--workspace-id", result["next_step"])

    def test_search_is_not_cut_at_the_default_page_and_prefers_live_records(self):
        live = {"ok": True, "workspaces": [_record("ws_live")]}
        result, calls, (status,) = self._run(
            "status", [live], status={"ok": True, "workspace_id": "ws_live"})
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [{"project_identity": "project-id", "limit": 500,
                                  "active_only": True}])
        self.assertEqual(status.call_args.args[1], "ws_live")

    def test_destroyed_record_is_found_when_no_live_record_carries_the_label(self):
        destroyed = {"ok": True, "workspaces": [
            _record("ws_gone", lifecycle="destroyed", state="destroyed")]}
        result, calls, (status,) = self._run(
            "status", [{"ok": True, "workspaces": []}, destroyed],
            status={"ok": True, "workspace_id": "ws_gone", "state": "destroyed"})
        self.assertEqual([call["active_only"] for call in calls], [True, False])
        self.assertEqual(status.call_args.args[1], "ws_gone")
        self.assertEqual(result["state"], "destroyed")

    def test_no_record_with_the_label_is_not_found_rather_than_ambiguous(self):
        empty = {"ok": True, "workspaces": [_record("ws_other", label="other")]}
        result, _calls, _mocks = self._run("destroy", [empty])
        self.assertEqual(result["code"], "workspace_not_found")
        self.assertIn("workspace list --remote vps", result["next_step"])

    def test_remote_destroy_names_the_checkout_removal_path(self):
        listing = {"ok": True, "workspaces": [_record("ws_ref")]}
        result, _calls, _mocks = self._run(
            "destroy", [listing],
            destroy={"ok": True, "destroyed": True, "checkout_retained": True})
        retention = result["checkout_retention"]
        self.assertEqual(retention["reason"], "checkout_not_owned_by_workspace")
        self.assertEqual(retention["commands"], [
            "./sb workspace reap --checkout <checkout-name> --remote vps --dry-run",
            "./sb workspace release <checkout-name> --remote vps",
            "./sb workspace reap --checkout <checkout-name> --remote vps --confirm",
        ])


class DestroyedStatusTests(unittest.TestCase):
    def test_status_after_destroy_reports_destroyed_not_ok(self):
        with tempfile.TemporaryDirectory() as temp:
            deploy_root = Path(temp) / "deploy-src"
            service = WorkspaceService(
                _LocalTarget(), JobStorage(temp, free_disk_reserve=0),
                deployment_root=deploy_root)
            checkout = deploy_root / "wt-workspace-1"
            checkout.mkdir(parents=True)
            locator = str(checkout.resolve())
            record, _ = service._register(
                project_identity="project:test", label="rev-head",
                namespace="project-abc", checkout_locator=locator,
                source="job-reference", deployment_proof={
                    "checkout_locator": locator,
                    "checkout_locator_digest": "sha256:" + hashlib.sha256(
                        locator.encode()).hexdigest()})
            request = TargetRequest(project_identity="project:test",
                                    workspace="rev-head", confirm=True)
            destroyed = service.destroy(TargetRequest(
                project_identity="project:test", workspace_id=record.workspace_id,
                workspace="rev-head", confirm=True))
            self.assertTrue(destroyed["checkout_retained"])
            self.assertTrue(checkout.is_dir())

            status = service.status(request)
            self.assertEqual(status["state"], "destroyed")
            self.assertEqual(
                lifecycle_lines("status", "rev-head", status),
                [f"rev-head: destroyed ({record.workspace_id})"])

            output = StringIO()
            args = SimpleNamespace(
                action="status", project_dir="/p", local=True, remote=None,
                workspace="rev-head", confirm=False, json=False)
            with patch("sandbox.commands.workspaces.durable_job_dependencies",
                       return_value={"workspace_service": service}), \
                    patch("sys.stdout", output):
                cmd_workspace(None, args)
            self.assertEqual(output.getvalue().strip(),
                             f"rev-head: destroyed ({record.workspace_id})")
            self.assertNotIn(": ok", output.getvalue())

    def test_ready_status_still_prints_ok(self):
        self.assertEqual(lifecycle_lines(
            "status", "unit", {"ok": True, "state": "ready"}), ["unit: ok"])


class CheckoutRetentionTextTests(unittest.TestCase):
    def test_destroy_text_names_release_and_reap(self):
        lines = lifecycle_lines(
            "destroy", "rev-head",
            {"ok": True, "destroyed": True, "checkout_retained": True},
            remote_name="xspeed-dev")
        self.assertEqual(lines[0], "rev-head: ok")
        self.assertIn("checkout retained", lines[1])
        self.assertIn("./sb workspace release <checkout-name> --remote xspeed-dev",
                      "\n".join(lines))
        self.assertIn("./sb workspace reap --checkout <checkout-name> --remote xspeed-dev --confirm",
                      "\n".join(lines))

    def test_ambiguity_text_lists_workspace_ids(self):
        lines = lifecycle_lines("destroy", "rev-head", {
            "ok": False, "code": "workspace_identity_ambiguous",
            "workspace_ids": ["ws_one", "ws_two"],
            "next_step": "rerun with --workspace-id <id>"})
        self.assertEqual(lines, [
            "rev-head: workspace_identity_ambiguous",
            "  workspace ids: ws_one, ws_two",
            "  next: rerun with --workspace-id <id>",
        ])


if __name__ == "__main__":
    unittest.main()
