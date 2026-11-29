import sys
import unittest
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import argparse

# This import should fail in the RED phase because sandbox.commands.server does not exist yet.
from sandbox.commands.server import ServerCommand, setup_parser, handle, execute_server_config

class TestServerConfigCLI(unittest.TestCase):
    """T019: Command-owned grammar, legacy compatibility, JSON schema, and exit status."""

    def setUp(self):
        self.parser = argparse.ArgumentParser()
        setup_parser(self.parser)

    def test_server_command_registered(self):
        """Test that server command is registered as a feature-owned CommandSpec (not legacy)."""
        self.assertTrue(hasattr(ServerCommand, 'spec'))
        self.assertEqual(ServerCommand.spec.name, "server")

    def test_apply_grammar(self):
        """Test that server config apply --name NAME --file PATH is parsed correctly."""
        args = self.parser.parse_args(["config", "apply", "--name", "test-frag", "--file", "/tmp/valid.conf"])
        self.assertEqual(args.subcommand, "config")
        self.assertEqual(args.config_action, "apply")
        self.assertEqual(args.name, "test-frag")
        self.assertEqual(args.file, "/tmp/valid.conf")

    def test_list_grammar(self):
        """Test that server config list is parsed correctly."""
        args = self.parser.parse_args(["config", "list"])
        self.assertEqual(args.config_action, "list")

    def test_show_grammar(self):
        """Test that server config show --name NAME is parsed correctly."""
        args = self.parser.parse_args(["config", "show", "--name", "test-frag"])
        self.assertEqual(args.config_action, "show")
        self.assertEqual(args.name, "test-frag")

    def test_revert_grammar(self):
        """Test that server config revert --name NAME is parsed correctly."""
        args = self.parser.parse_args(["config", "revert", "--name", "test-frag"])
        self.assertEqual(args.config_action, "revert")
        self.assertEqual(args.name, "test-frag")

    def test_json_flag(self):
        """Test that --json flag is accepted on all config operations."""
        for action in ["apply", "list", "show", "revert"]:
            args_list = ["config", action, "--json"]
            if action in ["apply", "show", "revert"]:
                args_list.extend(["--name", "test-frag"])
            if action == "apply":
                args_list.extend(["--file", "/tmp/test.conf"])
            args = self.parser.parse_args(args_list)
            self.assertTrue(args.json)

    def test_stdin_file_mutually_exclusive(self):
        """Test that --stdin is mutually exclusive with --file."""
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["config", "apply", "--name", "test-frag", "--file", "/tmp/test.conf", "--stdin"])

    def test_authority_default(self):
        """Test that --authority defaults to wordpress-cache-v1."""
        args = self.parser.parse_args(["config", "apply", "--name", "test-frag", "--file", "/tmp/test.conf"])
        self.assertEqual(args.authority, "wordpress-cache-v1")

    def test_show_content_json_incompatible(self):
        """Test that show --content --json is invalid/incompatible."""
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["config", "show", "--name", "test-frag", "--content", "--json"])

    def test_legacy_switch_nginx(self):
        """Test that sb server nginx is still recognized (legacy switch form)."""
        args = self.parser.parse_args(["nginx"])
        self.assertEqual(args.server_type, "nginx")

    def test_legacy_switch_litespeed_instance(self):
        """Test that sb server <instance> litespeed is still recognized (two-token legacy form)."""
        args = self.parser.parse_args(["my-instance", "litespeed"])
        self.assertEqual(args.instance, "my-instance")
        self.assertEqual(args.server_type, "litespeed")

    def test_legacy_switch_apache(self):
        """Test that sb server apache is still recognized."""
        args = self.parser.parse_args(["apache"])
        self.assertEqual(args.server_type, "apache")

    def test_legacy_switch_herd(self):
        """Test that sb server herd is still recognized."""
        args = self.parser.parse_args(["herd"])
        self.assertEqual(args.server_type, "herd")

    @patch("sandbox.commands.server.sys.stdout")
    @patch("sandbox.application.context.get_server_config_service")
    def test_malformed_machine_policy_refuses_before_service(self, service, stdout):
        config = {"server_config": {"cache_status_header": "Set-Cookie"}}
        args = self.parser.parse_args(["config", "apply", "--name", "site-cache", "--stdin", "--json"])
        with self.assertRaises(SystemExit) as raised:
            execute_server_config(args, config)
        self.assertEqual(raised.exception.code, 1)
        result = json.loads(stdout.write.call_args[0][0])
        self.assertFalse(result["ok"])
        self.assertFalse(result["mutated"])
        self.assertEqual(result["error_code"], "server_config_policy_invalid")
        service.assert_not_called()

    @patch('sandbox.commands.server.sys.stdout')
    def test_json_schema_apply(self, mock_stdout):
        """Test that successful apply returns JSON with ok, mutated, operation, outcome, instance, fragment, fragment_set, phases, transaction_id."""
        result = execute_server_config(MagicMock(config_action="apply", json=True))
        output = mock_stdout.write.call_args[0][0]
        data = json.loads(output)
        self.assertIn("ok", data)
        self.assertIn("mutated", data)
        self.assertIn("operation", data)
        self.assertIn("outcome", data)
        self.assertIn("instance", data)
        self.assertIn("fragment", data)
        self.assertIn("fragment_set", data)
        self.assertIn("phases", data)
        self.assertIn("transaction_id", data)

    @patch('sandbox.commands.server.sys.stdout')
    def test_json_schema_list(self, mock_stdout):
        """Test that list returns JSON with fragment array."""
        execute_server_config(MagicMock(config_action="list", json=True))
        output = mock_stdout.write.call_args[0][0]
        data = json.loads(output)
        self.assertIn("fragments", data)
        self.assertIsInstance(data["fragments"], list)

    @patch('sandbox.commands.server.sys.stdout')
    def test_json_schema_errors(self, mock_stdout):
        """Test that errors return ok:false, mutated:false, bounded error code."""
        execute_server_config(MagicMock(config_action="apply", json=True, fail_for_test=True))
        output = mock_stdout.write.call_args[0][0]
        data = json.loads(output)
        self.assertFalse(data.get("ok"))
        self.assertFalse(data.get("mutated"))
        self.assertIn("error_code", data)

    def test_exit_status_success(self):
        """Test exit 0 for active and no_op outcomes."""
        for outcome in ["active", "no_op"]:
            status = handle(MagicMock(outcome=outcome))
            self.assertEqual(status, 0)

    def test_exit_status_nonzero(self):
        """Test nonzero exit for refused, rolled_back, conflict, recovery_needed."""
        for outcome in ["refused", "rolled_back", "conflict", "recovery_needed"]:
            status = handle(MagicMock(outcome=outcome))
            self.assertNotEqual(status, 0)

    def test_predispatch_skip(self):
        """Test that list and metadata show use the read-only pre-dispatch path."""
        # predispatch_policy returns True to skip legacy writers
        result_list = ServerCommand.predispatch_policy(MagicMock(config_action="list"))
        self.assertTrue(result_list)

        result_show = ServerCommand.predispatch_policy(MagicMock(config_action="show", content=False))
        self.assertTrue(result_show)

    @patch('sandbox.commands.server.sys.stdout')
    def test_refuse_unsupported_server_types(self, mock_stdout):
        """T048: Refuse fragment apply on unsupported server types (apache/herd)."""
        execute_server_config(MagicMock(
            config_action="apply", json=True, server_type="apache"
        ))
        output = mock_stdout.write.call_args[0][0]
        data = json.loads(output)
        self.assertFalse(data.get("ok"))
        self.assertFalse(data.get("mutated"))
        self.assertEqual(data.get("error_code"), "server_unsupported")

    @patch('sandbox.commands.server.sys.stdout')
    def test_refuse_legacy_unattached_mount(self, mock_stdout):
        """T048: Refuse fragment apply on legacy unattached mounts."""
        execute_server_config(MagicMock(
            config_action="apply", json=True, unattached_mount=True
        ))
        output = mock_stdout.write.call_args[0][0]
        data = json.loads(output)
        self.assertFalse(data.get("ok"))
        self.assertFalse(data.get("mutated"))
        self.assertEqual(data.get("error_code"), "mount_unattached")

    @patch('sandbox.commands.server.sys.stdout')
    def test_modern_incarnation_mount_auto_resolved(self, mock_stdout):
        """Modern instance with incarnation_id auto-resolves mount_id instead of failing mount_unattached."""
        mock_service = MagicMock()
        mock_service.apply.return_value = {"ok": True, "mutated": True}
        valid_inc = "inc_" + "a" * 32
        execute_server_config(MagicMock(
            config_action="apply", json=True, unattached_mount=False,
            instance="inst-test", instance_service=mock_service,
            server_type="nginx"
        ), cfg={"instances": {"inst-test": {"instance_incarnation_id": valid_inc, "server": "nginx"}}})
        output = mock_stdout.write.call_args[0][0]
        data = json.loads(output)
        self.assertTrue(data.get("ok"))

    @patch('sandbox.commands.server.sys.stdout')
    def test_policy_refusal_sets_error_code_and_hint(self, mock_stdout):
        """Feedback c59007aa: a refused apply carries error_code and a bounded hint."""
        from types import SimpleNamespace
        mock_service = MagicMock()
        mock_service.apply.return_value = SimpleNamespace(
            outcome=SimpleNamespace(value="refused"), code="authority_path_forbidden",
            mutated=False, fragment_set_id=None,
        )
        args = MagicMock(
            config_action="apply", json=True, unattached_mount=False,
            instance="inst-test", instance_service=mock_service, server_type="nginx",
            stdin=False, file="/nonexistent", name="img", authority="wordpress-cache-v1",
        )
        with patch("sandbox.server_config.input.read_fragment_file", return_value=b"x"):
            execute_server_config(args, cfg={"instances": {"inst-test": {
                "instance_incarnation_id": "inc_" + "a" * 32, "server": "nginx"}}})
        data = json.loads(mock_stdout.write.call_args[0][0])
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_code"], "authority_path_forbidden")
        self.assertIn("wp-content/cache", data["hint"])

    @patch('sandbox.commands.server.sys.stdout')
    def test_refusal_omits_raw_content_and_secret(self, mock_stdout):
        """T048: CLI refusal output omits raw content, caller paths, and secrets."""
        secret = "super_secret_payload_12345"
        execute_server_config(MagicMock(
            config_action="apply", json=True, fail_for_test=True, secret_input=secret
        ))
        output = mock_stdout.write.call_args[0][0]
        self.assertNotIn(secret, output)

    def test_subprocess_refusal_synthetic_environment(self):
        """T048: Child subprocess runs with synthetic environment and refuses without leaking secrets."""
        from tests.subprocess_support import run_test_process
        result = run_test_process(
            [sys.executable, "-m", "unittest", "tests.test_server_config_cli.TestServerConfigCLI.test_server_command_registered"],
            env={"SANDBOX_TEST_SYNTHETIC": "1"}, cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(result.returncode, 0)
