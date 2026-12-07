"""`sb instances` identity projection and the instance-name ambiguity guard."""
from __future__ import annotations

import contextlib
import io
import json
import types
import unittest
from unittest import mock

import sandbox_core as sc
import sandbox.core._dash as dash


ROOT_A = "/work/a/plugin"
ROOT_B = "/work/b/plugin"


def _registry(*entries):
    return {f"{e['root']}::{e['label']}": dict(e) for e in entries}


def _instances(*names):
    return {
        name: {"wordpress_port": 8100 + i, "mailpit_port": 8200 + i,
               "server": "nginx"}
        for i, name in enumerate(names)
    }


@contextlib.contextmanager
def _patched_rows(registry, instances, running=False):
    with mock.patch.object(sc, "registry_all", return_value=registry), \
            mock.patch.object(dash, "_core", return_value=sc), \
            mock.patch.object(dash, "_local_yaml", return_value={
                "instances": {n: {"autologin_token": "secret-token"}
                              for n in instances}}), \
            mock.patch.object(dash, "resolve_instances", return_value=instances), \
            mock.patch.object(dash, "site_url",
                              side_effect=lambda ic, probe=False:
                              f"http://localhost:{ic['wordpress_port']}"), \
            mock.patch.object(dash, "focus_file",
                              return_value=mock.Mock(exists=lambda: False)), \
            mock.patch.object(dash, "mcp_server_name",
                              side_effect=lambda n: f"sandbox-{n}"), \
            mock.patch.object(dash, "_instance_running",
                              return_value=running) as probe:
        yield probe


class TestRegistryFindInstanceAmbiguity(unittest.TestCase):
    def test_unique_name_returns_its_record(self):
        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin"},
            {"root": ROOT_B, "label": "default", "instance": "plugin-2"},
        )
        with mock.patch.object(sc, "registry_all", return_value=registry):
            self.assertEqual(sc.registry_find_instance("plugin")["root"], ROOT_A)
            self.assertIsNone(sc.registry_find_instance("missing"))
            self.assertFalse(sc.instance_name_taken("missing"))

    def test_duplicated_name_has_no_owner_but_stays_taken(self):
        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin"},
            {"root": ROOT_B, "label": "default", "instance": "plugin"},
        )
        with mock.patch.object(sc, "registry_all", return_value=registry):
            self.assertIsNone(sc.registry_find_instance("plugin"))
            self.assertEqual(len(sc.registry_instance_matches("plugin")), 2)
            # A new record must not reuse an ambiguous name.
            self.assertTrue(sc.instance_name_taken("plugin"))

    def test_delete_refuses_an_ambiguous_name(self):
        import sandbox.commands.instances_cmd as commands

        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin"},
            {"root": ROOT_B, "label": "default", "instance": "plugin"},
        )
        args = types.SimpleNamespace(action="delete", name="plugin",
                                     remote=None, local=False)
        with mock.patch.object(sc, "registry_all", return_value=registry), \
                mock.patch.object(commands, "_core", return_value=sc), \
                mock.patch.object(commands, "_cmd_instance") as inner, \
                self.assertRaises(SystemExit):
            commands.cmd_instance({}, args)
        inner.assert_not_called()


class TestCollectInstanceRowsIdentity(unittest.TestCase):
    def test_same_basename_and_label_rows_carry_distinct_roots(self):
        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin",
             "status": "ready", "is_default": True},
            {"root": ROOT_B, "label": "default", "instance": "plugin-2",
             "status": "stopped", "is_default": False},
        )
        with _patched_rows(registry, _instances("plugin", "plugin-2")):
            rows = {r["name"]: r for r in dash.collect_instance_rows({})}

        a, b = rows["plugin"], rows["plugin-2"]
        self.assertEqual((a["project"], a["label"]), (b["project"], b["label"]))
        self.assertEqual(a["root"], ROOT_A)
        self.assertEqual(b["root"], ROOT_B)
        self.assertTrue(a["registered"] and b["registered"])
        self.assertEqual((a["status"], a["is_default"]), ("ready", True))
        self.assertEqual((b["status"], b["is_default"]), ("stopped", False))

    def test_unowned_and_ambiguous_blocks_are_unregistered(self):
        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "dup"},
            {"root": ROOT_B, "label": "qa", "instance": "dup"},
        )
        with _patched_rows(registry, _instances("dup", "orphan")):
            rows = {r["name"]: r for r in dash.collect_instance_rows({})}
        for name in ("dup", "orphan"):
            row = rows[name]
            self.assertFalse(row["registered"], name)
            self.assertIsNone(row["root"], name)
            self.assertIsNone(row["status"], name)
            self.assertIsNone(row["is_default"], name)

    def test_unprobed_runtime_is_null_not_stopped(self):
        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin",
             "status": "ready", "is_default": True},
        )
        with _patched_rows(registry, _instances("plugin")) as probe:
            rows = dash.collect_instance_rows({}, probe_runtime=False)
        probe.assert_not_called()
        self.assertIsNone(rows[0]["running"])

        with _patched_rows(registry, _instances("plugin"), running=True):
            rows = dash.collect_instance_rows({})
        self.assertIs(rows[0]["running"], True)

    def test_cmd_instances_human_output_does_not_claim_stopped(self):
        import sandbox.commands.instances_cmd as commands

        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin",
             "status": "ready", "is_default": True},
        )
        args = types.SimpleNamespace(project_dir=None, json=False,
                                     remote=None, local=False)
        output = io.StringIO()
        with _patched_rows(registry, _instances("plugin")), \
                contextlib.redirect_stdout(output):
            commands.cmd_instances({}, args)
        text = output.getvalue()
        self.assertIn("unknown", text)
        self.assertNotIn("stopped", text)

    def test_cmd_instances_json_carries_identity_without_login_url(self):
        import sandbox.commands.instances_cmd as commands

        registry = _registry(
            {"root": ROOT_A, "label": "default", "instance": "plugin",
             "status": "ready", "is_default": True},
        )
        args = types.SimpleNamespace(project_dir=None, json=True,
                                     remote=None, local=False)
        output = io.StringIO()
        with _patched_rows(registry, _instances("plugin")), \
                contextlib.redirect_stdout(output):
            commands.cmd_instances({}, args)
        row = json.loads(output.getvalue())["instances"][0]
        self.assertEqual(row["root"], ROOT_A)
        self.assertEqual(row["status"], "ready")
        self.assertIs(row["is_default"], True)
        self.assertIs(row["registered"], True)
        self.assertIsNone(row["running"])
        self.assertNotIn("login_url", row)
        self.assertNotIn("secret-token", output.getvalue())


class TestRemotePublicProjection(unittest.TestCase):
    def test_remote_rows_keep_identity_and_drop_secrets(self):
        import sandbox.core._remote as remote

        response = types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "instances": [{
                "name": "plugin", "label": "default", "status": "ready",
                "running": None, "root": ROOT_A, "is_default": True,
                "registered": True,
                "login_url": "https://x.test/?sandbox_autologin=secret-token",
                "autologin_token": "secret-token",
                "bridge_token": "bridge-secret",
            }]}) + "\n",
            stderr="",
        )
        with mock.patch.object(remote, "remote_sb_path", return_value="/srv/sb"), \
                mock.patch.object(remote, "ssh_run", return_value=response):
            rows = remote.list_remote_instances({"ssh": "host"})

        self.assertEqual(rows, [{
            "name": "plugin", "label": "default", "status": "ready",
            "running": None, "root": ROOT_A, "is_default": True,
            "registered": True,
        }])
        dumped = json.dumps(rows)
        self.assertNotIn("secret-token", dumped)
        self.assertNotIn("bridge-secret", dumped)


if __name__ == "__main__":
    unittest.main()
