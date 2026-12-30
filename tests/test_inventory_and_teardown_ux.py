"""Turn-efficiency tasks 1.3 and 1.6 (host/stack): inventory, teardown preview, remedies."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sandbox.commands import host_stack
from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import server_cli_dispatch as dispatch
from sandbox.hosting import stack_registry
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]

STACK = {"kind": "stack", "slug": "pr-7", "project": "hub-pr-7", "environment": "sandbox",
         "compose_project": "sandbox-host-hub-pr-7-sandbox", "lifetime": "temporary",
         "expires_at": "2026-12-09T00:00:00Z", "copy_id": "0000000a",
         "hostnames": ["admin-pr-7.example.test", "hub-pr-7.example.test",
                       "renderer-pr-7.example.test", "mail-pr-7.example.test"]}
TARGET = {"kind": "target", "project": "notes", "environment": "sandbox",
          "compose_project": "sandbox-host-notes-sandbox", "lifetime": "permanent",
          "expires_at": None, "hostnames": ["notes.example.test"]}


def _list_args(**values):
    base = {"remote": "box", "name": None, "query": None, "json": True}
    base.update(values)
    return SimpleNamespace(**base)


class StackListTests(unittest.TestCase):
    def listed(self, args, *, entry=None, listing=None):
        store = Mock()
        store.list.return_value = listing or {
            "records": [dict(STACK), dict(TARGET)], "invalid": [{"compose_project": "sandbox-host-x",
                                                                   "reason": "unreadable"}],
            "unclassified": ["sandbox-host-orphan"], "policy": {"total": 3}}
        with patch.object(host_stack, "_entry", return_value=entry or {}) as lookup, \
                patch.object(stack_registry, "read", return_value={"stacks": {}}), \
                patch.object(host_stack, "_store", return_value=store):
            payload = host_stack._list(args)
        lookup.assert_called_once_with("box")
        return payload

    def test_rows_keep_their_keys_and_gain_urls_panel_and_commands(self):
        payload = self.listed(_list_args())
        stack, target = payload["stacks"][0], payload["targets"][0]
        for key in host_stack.RECORD_FIELDS:
            self.assertIn(key, stack)
            self.assertIn(key, target)
        self.assertEqual((stack["lifetime"], stack["expires_at"], stack["compose_project"]),
                         ("temporary", "2026-12-09T00:00:00Z", "sandbox-host-hub-pr-7-sandbox"))
        self.assertEqual(stack["urls"], {"admin": "https://admin-pr-7.example.test/",
                                         "hub": "https://hub-pr-7.example.test/",
                                         "app": "https://renderer-pr-7.example.test/",
                                         "mailpit": "https://mail-pr-7.example.test/"})
        self.assertEqual(stack["panel_path"], "/hosting/box/pr-7")
        self.assertIsNone(stack["panel_url"])
        self.assertEqual(stack["commands"], {
            "delete_cmd": "sb host stack down --remote box --name pr-7 --confirm",
            "login_cmd": "sb host login-url --remote box --name pr-7 --confirm",
            "exec_cmd": "sb host exec --remote box --name pr-7 --service <service> -- <command>",
            "logs_cmd": "sb host logs --remote box --name pr-7 --lines 200"})
        self.assertEqual(target["commands"]["delete_cmd"],
                         "sb host destroy --remote box --target notes/sandbox --confirm")
        self.assertTrue(target["panel_path"].startswith("/hosting#"))
        self.assertEqual(payload["unclassified"], ["sandbox-host-orphan"])
        self.assertEqual(payload["invalid"][0]["compose_project"], "sandbox-host-x")
        self.assertNotIn("filters", payload)

    def test_panel_url_uses_a_registered_panel_origin_only(self):
        payload = self.listed(_list_args(), entry={"panel_url": "http://box.tail.ts.net:8780/"})
        self.assertEqual(payload["stacks"][0]["panel_url"], "http://box.tail.ts.net:8780/hosting/box/pr-7")
        for bad in ("javascript:alert(1)", "http://user:pw@box/", 7):
            with self.subTest(bad=bad):
                payload = self.listed(_list_args(), entry={"panel_url": bad})
                self.assertIsNone(payload["stacks"][0]["panel_url"])

    def test_set_panel_records_the_address_the_rows_use(self):
        from sandbox.commands import remote as remote_command
        stored = {}
        with patch.object(remote_command.sr, "get_remote", return_value={"ssh": "x"}), \
                patch.object(remote_command.sr, "put_remote",
                             side_effect=lambda name, **fields: stored.update({name: fields})):
            def set_panel(url):
                with redirect_stdout(io.StringIO()):
                    remote_command.cmd_remote({}, SimpleNamespace(
                        action="set-panel", name="box", ssh_url=url, json=True))
            set_panel("http://box.tail.ts.net:8780/")
            payload = self.listed(_list_args(), entry=stored["box"])
            self.assertEqual(payload["stacks"][0]["panel_url"], "http://box.tail.ts.net:8780/hosting/box/pr-7")
            stored.clear()
            for bad in (None, "http://user:pw@box/", "http://box/path", "box:8780",
                        "http://box:99999", "http://box:٨٠", "http://box:0", "http://box..ts.net", "http://-box"):
                with self.subTest(bad=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    set_panel(bad)
            self.assertEqual(stored, {})

    def test_name_and_query_filter_rows_and_are_reported(self):
        payload = self.listed(_list_args(name="pr-7"))
        self.assertEqual([row["slug"] for row in payload["stacks"]], ["pr-7"])
        self.assertEqual(payload["targets"], [])
        self.assertEqual(payload["filters"], {"name": "pr-7", "query": None})
        payload = self.listed(_list_args(query="  NOTES.example "))
        self.assertEqual(payload["stacks"], [])
        self.assertEqual([row["project"] for row in payload["targets"]], ["notes"])
        self.assertEqual((payload["unclassified"], payload["invalid"]), ([], []))
        with self.assertRaises(host_stack.StackCommandError) as caught:
            self.listed(_list_args(query="x" * 201))
        self.assertEqual(caught.exception.code, host_stack.QUERY_INVALID)

    def test_a_truncated_listing_stays_marked(self):
        payload = self.listed(_list_args(), listing={"records": [dict(STACK)], "invalid": [],
                                                     "unclassified": [], "policy": None,
                                                     "truncated": True})
        self.assertIs(payload["truncated"], True)

    def test_text_output_names_the_delete_command(self):
        text = host_stack._render_text(self.listed(_list_args()))
        self.assertIn("delete: sb host stack down --remote box --name pr-7 --confirm", text)
        self.assertIn("panel: /hosting/box/pr-7", text)


class SourceIndependentDispatchTests(unittest.TestCase):
    def test_joined_list_and_status_all_never_stage_source(self):
        joined = {"joined": True, "control_transport": "tailscale"}
        for action, sub, extra in (("stack", "list", {}), ("status", None, {"all": True})):
            with self.subTest(action=action), \
                    patch("sandbox.core._remote.get_remote", return_value=joined), \
                    patch("sandbox.application.server_cli.dispatch_server_cli") as submit:
                args = SimpleNamespace(action=action, image_action=sub, remote="box",
                                       project_dir="/nonexistent/not-a-checkout", template=None,
                                       json=True, request_id=None, **extra,
                                       _server_cli_argv=("host", action, "--remote", "box", "--json"))
                self.assertFalse(dispatch.dispatch_host_if_selected(args))
                submit.assert_not_called()
        self.assertFalse(dispatch.source_independent_read(SimpleNamespace(action="status", all=False)))
        self.assertTrue(hosting_cmd._host_predispatch_policy(SimpleNamespace(action="status", all=True)))

    def test_cli_from_a_non_git_directory_needs_no_hosting_manifest(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
            env = {"SANDBOX_HOME": home, "HOME": home, "SANDBOX_AUTO_UPDATE": "0",
                   "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            for argv in (["host", "stack", "list", "--remote", "nosuch", "--json"],
                         ["host", "status", "--remote", "nosuch", "--all", "--json"]):
                with self.subTest(argv=argv):
                    result = run_test_process([str(ROOT / "sb"), *argv], cwd=cwd, env=env,
                                              capture_output=True, text=True, timeout=120)
                    self.assertEqual(result.returncode, 1, result.stderr[-500:])
                    payload = json.loads(result.stdout.strip().splitlines()[-1])
                    self.assertEqual(payload["code"], "stack_remote_unknown")
                    self.assertNotIn("sandbox.hosting.yml", result.stdout + result.stderr)
                    self.assertNotIn("Traceback", result.stderr)


class HostStatusAllTests(unittest.TestCase):
    def test_status_all_reports_the_stack_inventory_with_a_pointer(self):
        listed = {"ok": True, "action": "stack-list", "remote": "box", "stacks": [], "targets": []}
        args = SimpleNamespace(action="status", image_action=None, remote="box", all=True, json=True,
                               environment=None, target=None, name=None, query=None)
        output = io.StringIO()
        with patch.object(host_stack, "_list", return_value=dict(listed)), redirect_stdout(output):
            hosting_cmd.cmd_host({}, args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["action"], "status-all")
        self.assertEqual(payload["see"], "sb host stack list --remote box --json")

    def test_status_all_refuses_a_manifest_selector(self):
        args = SimpleNamespace(action="status", image_action=None, remote="box", all=True, json=True,
                               environment="production", target=None, name=None, query=None)
        with patch.object(host_stack, "_list") as listing, self.assertRaises(SystemExit):
            hosting_cmd.cmd_host({}, args)
        listing.assert_not_called()


class RuntimeMismatchRemedyTests(unittest.TestCase):
    def test_remedies_come_from_the_shared_verdict_never_remote_up(self):
        cases = ((None, ["./sb remote service status box", "./sb remote service diagnostics box"]),
                 ({"compatibility": {"state": "protocol_newer", "ok": False}},
                  ["./sb remote service migrate box --plan", "./sb remote service migrate box --confirm"]),
                 ({"compatibility": {"state": "protocol_too_old", "ok": False}},
                  ["./sb remote service status box", "./sb remote service migrate box --plan"]))
        for status, expected in cases:
            with self.subTest(status=status), \
                    patch.object(hosting_cmd.remote, "get_remote", return_value={}), \
                    patch.object(hosting_cmd.remote, "remote_runtime_status_for_operation",
                                 return_value=status):
                self.assertEqual(hosting_cmd._runtime_mismatch_details("box")[1], expected)
                message = hosting_cmd._runtime_mismatch_details("box")[0]
                self.assertEqual(message.count("./sb "), 1, message)
                if status is not None and status["compatibility"]["state"] == "protocol_too_old":
                    self.assertNotIn("migrate", message)
        self.assertEqual(hosting_cmd._runtime_mismatch_details("Bad Name")[1], [])
        source = (ROOT / "sandbox" / "commands" / "hosting.py").read_text()
        self.assertNotIn("update the remote with: ./sb remote up", source)


class PlanEdgePreflightTests(unittest.TestCase):
    def test_plan_runs_the_apply_wildcard_preflight_read_only(self):
        import sandbox.core._cloudflare as cloudflare
        exact = {"cloudflare": {"dns": "exact"}, "routes": [{"hostname": "a.example.test"}]}
        with patch.object(hosting_cmd, "_wildcard_preflight") as preflight:
            self.assertEqual(host_stack._plan_edge_preflight({}, "box", exact, {}),
                             {"checked": False, "reason": "not_wildcard"})
        preflight.assert_not_called()
        wildcard = {"project": "p", "environment": "sandbox", "cloudflare": {"dns": "wildcard"},
                    "routes": [{"hostname": "a.example.test"}]}
        with patch.object(cloudflare, "Client", side_effect=cloudflare.CloudflareError("off", "provider_auth")):
            self.assertEqual(host_stack._plan_edge_preflight({}, "box", wildcard, {}),
                             {"checked": False, "reason": "provider_auth"})
        refusal = host_stack.hosting.HostingError("wildcard_name_ineligible: a.example.test has its own A")
        with patch.object(cloudflare, "Client", return_value=object()), \
                patch.object(hosting_cmd, "_wildcard_preflight", side_effect=refusal):
            with self.assertRaisesRegex(host_stack.hosting.HostingError, "wildcard_name_ineligible"):
                host_stack._plan_edge_preflight({}, "box", wildcard, {})
        with patch.object(cloudflare, "Client", return_value=object()), \
                patch.object(hosting_cmd, "_wildcard_preflight") as preflight:
            self.assertEqual(host_stack._plan_edge_preflight({}, "box", wildcard, {}),
                             {"checked": True, "zone": "example.test"})
        self.assertIsNone(preflight.call_args.args[2])


class HereOwnerLabelTests(unittest.TestCase):
    def label(self, value, **args):
        from sandbox.hosting import here_source, server_cli_here as here
        namespace = SimpleNamespace(action="stack", owner=None, **args)
        with patch.object(here_source, "_git", return_value=value):
            return here._owner_label(namespace, ["host", "stack", "up", "--here"], Path("/x"))

    def test_display_label_is_validated_before_staging(self):
        from sandbox.hosting.server_cli_here import HereRefusal
        self.assertEqual(self.label("  Ada   Lovelace \n"), ["--owner=Ada Lovelace"])
        self.assertEqual(self.label(""), [])
        for bad in ("ada@example.test", "x" * 201, "Ada\x07"):
            with self.subTest(bad=bad), self.assertRaises(HereRefusal) as caught:
                self.label(bad)
            self.assertEqual(caught.exception.code, "host_here_owner_label_invalid")


class InstanceDeleteDryRunTests(unittest.TestCase):
    def setUp(self):
        from sandbox.commands import instances_cmd
        self.cmd = instances_cmd
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.wp = self.base / "wp-demo"
        self.wp.mkdir()
        forbidden = AssertionError("dry run mutated")
        for name in ("compose", "_write_local_yaml", "_cleanup_instance_routes",
                     "_refresh_caddy_routes_after_instance_delete", "wpcli", "_herd"):
            self.enterContext(patch.object(instances_cmd, name, side_effect=forbidden))
        self.enterContext(patch.object(instances_cmd.shutil, "rmtree", side_effect=forbidden))
        core = SimpleNamespace(registry_find_instance=lambda name: {"root": "/proj", "label": "default"},
                               registry_remove=Mock(side_effect=forbidden),
                               project_lock=lambda root: _NullLock())
        self.enterContext(patch.object(instances_cmd, "_core", return_value=core))
        self.enterContext(patch.object(instances_cmd, "resolve_instances", return_value={"demo": {}}))
        self.enterContext(patch.object(instances_cmd, "_local_yaml", return_value={"instances": {"demo": {}}}))
        for name, path in (("wp_dir", self.wp), ("snapshots_dir", self.base / "snap"),
                           ("focus_file", self.base / ".focus"), ("active_project_file", self.base / ".ap"),
                           ("compose_file", self.base / "compose.yml")):
            self.enterContext(patch.object(instances_cmd, name, return_value=path))

    def args(self, **values):
        base = dict(action="delete", name="demo", yes=False, json=True, dry_run=True, local=False,
                    remote=None, creation_context_json=None, expected_incarnation=None)
        base.update(values)
        return SimpleNamespace(**base)

    def test_local_dry_run_previews_artifacts_and_changes_nothing(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.cmd.cmd_instance({}, self.args())
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["dry_run"], payload["mutations"], payload["kind"]), (True, 0, "docker"))
        self.assertEqual(payload["would_remove"]["paths"], [str(self.wp)])
        self.assertEqual(payload["would_remove"]["config_block"], "instances.demo in sandbox.local.yml")
        self.assertTrue(payload["would_remove"]["registry_entry"])
        self.assertEqual(payload["confirm_cmd"], "sb instance delete demo --yes")
        self.assertTrue(self.wp.exists())

    def test_remote_dry_run_sends_nothing(self):
        from sandbox.core import _remote
        output = io.StringIO()
        with patch.object(_remote, "get_remote", return_value={"provisioned": True}), \
                patch.object(_remote, "delete_remote_instance", side_effect=AssertionError("sent")), \
                redirect_stdout(output):
            self.cmd.cmd_instance({}, self.args(remote="box"))
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["target"], payload["remote"]), ("remote", "box"))
        self.assertEqual(payload["confirm_cmd"], "sb instance delete demo --yes --remote box")

    def test_dry_run_keeps_conditional_owner_checks(self):
        with self.assertRaises(SystemExit):
            self.cmd.cmd_instance({}, self.args(expected_incarnation="inc_" + "0" * 32))

    def test_dry_run_is_delete_only(self):
        with self.assertRaises(SystemExit):
            self.cmd.cmd_instance({}, self.args(action="suspend"))


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class LeafHelpSchemaTests(unittest.TestCase):
    def test_list_commands_document_their_json_within_budget(self):
        from sandbox.cli_help import leaf_help
        from tests.test_cli_leaf_help import _real_parser
        parser = _real_parser()
        for argv in (["remote", "list", "--help"], ["host", "stack", "list", "--help"],
                     ["instance", "list", "--help"], ["workspace", "list", "--help"]):
            with self.subTest(argv=argv):
                text = leaf_help(parser, argv)
                self.assertIn("\njson:\n", text)
                self.assertLessEqual(len(text.splitlines()), 30)


if __name__ == "__main__":
    unittest.main()
