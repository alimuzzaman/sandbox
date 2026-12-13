"""The root helper for Sandbox's RexEnv instance builds only fixed commands.

tools/rexenv-helper/sandbox-rexenv-helper.py runs as root through one sudoers
line, so every argument it accepts is checked here without running anything.
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from sandbox.hosting.follow.tick import user_manager_environment
from tests.subprocess_support import run_test_process

HELPER = Path(__file__).resolve().parents[1] / "tools" / "rexenv-helper" / "sandbox-rexenv-helper.py"


def load_helper():
    spec = importlib.util.spec_from_file_location("sandbox_rexenv_helper", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load_helper()

CONFIG = {
    "user": "sandbox-rex", "group": "sandbox-rex", "home": "/var/lib/sandbox-rexenv",
    "rex": "/opt/sandbox-rexenv/current/usr/bin/rex", "netns": "sandbox-rexenv",
    "slice": "sandbox-rexenv.slice", "resolv_conf": "/etc/sandbox-rexenv/resolv.conf",
    "controller_user": "alim", "allowed_roots": ["/home/alim/sandbox"],
    "tool_roots": ["/opt/sandbox-rexenv"],
}
DOLLAR_ARGS = ["echo $x;", "$HOME", "${HOME}", "a$$b", "$", "plain"]


class TestRexVerb(unittest.TestCase):
    def test_rex_runs_as_the_instance_user_with_a_clean_environment(self):
        argv = helper.build(["rex", "--", "site", "list"], CONFIG)
        self.assertEqual(argv[:4], ["/usr/bin/timeout", "-k", "5", "300"])
        self.assertEqual(argv[4:7], ["/usr/bin/nsenter", "--net=/run/netns/sandbox-rexenv", "--"])
        self.assertEqual(argv[7:11], ["/usr/sbin/runuser", "-u", "sandbox-rex", "--"])
        self.assertIn("-i", argv)
        self.assertIn("HOME=/var/lib/sandbox-rexenv", argv)
        self.assertEqual(argv[-4:], [CONFIG["rex"], "--json", "site", "list"])

    def test_rex_timeout_bounds_the_root_process(self):
        argv = helper.build(["rex", "--timeout", "900", "--", "site", "create", "x"], CONFIG)
        self.assertEqual(argv[:4], ["/usr/bin/timeout", "-k", "5", "900"])
        for bad in (["--timeout"], ["--timeout", "0"], ["--timeout", "9999"],
                    ["--timeout", "-1"], ["--timeout", "ten"]):
            with self.subTest(bad=bad), self.assertRaises(helper.HelperError):
                helper.build(["rex", *bad, "--", "site", "list"], CONFIG)

    def test_instance_wide_commands_are_refused(self):
        for argv in (["stop"], ["restart"], ["update"], ["php", "install", "8.4"],
                     ["db", "versions", "remove"], ["site", "delete", "--all"],
                     ["--verbose", "stop"], ["start"],
                     ["config", "set", "edge_https_port", "443"]):
            with self.subTest(argv=argv), self.assertRaises(helper.HelperError):
                helper.build(["rex", *argv], CONFIG)

    def test_empty_and_unknown_verbs_are_refused(self):
        for argv in ([], ["rex"], ["rex", "--"], ["shell"], ["stop-run"],
                     ["stop-run", "sshd"], ["stop-run", "a", "b"]):
            with self.subTest(argv=argv), self.assertRaises(helper.HelperError):
                helper.build(argv, CONFIG)


class TestRunVerb(unittest.TestCase):
    def run_args(self, **overrides):
        values = {"unit": "sandbox-rexenv-run-abc123", "timeout": "600",
                  "cwd": "/home/alim/sandbox/wp/demo"}
        values.update(overrides)
        args = []
        for key, value in values.items():
            if value is not None:
                args += [f"--{key}", value]
        return ["run", *args, "--", "php", "wp-cli.phar", "option", "get", "home"]

    def test_run_is_a_transient_unit_in_the_namespace_and_slice(self):
        with mock.patch.object(helper.os.path, "realpath", side_effect=lambda p: p):
            argv = helper.build(self.run_args(), CONFIG)
        self.assertEqual(argv[0], "/usr/bin/systemd-run")
        for expected in ("--pipe", "--wait", "--unit=sandbox-rexenv-run-abc123",
                         "--uid=sandbox-rex", "--slice=sandbox-rexenv.slice",
                         "--property=NetworkNamespacePath=/run/netns/sandbox-rexenv",
                         "--property=RuntimeMaxSec=600",
                         "--property=NoNewPrivileges=yes",
                         "--property=ProtectSystem=full", "--property=ProtectHome=tmpfs",
                         "--property=BindPaths=/home/alim/sandbox",
                         "--working-directory=/home/alim/sandbox/wp/demo"):
            self.assertIn(expected, argv)
        self.assertEqual(argv[-6:], ["--", "php", "wp-cli.phar", "option", "get", "home"])

    def test_run_escapes_dollar_signs_for_the_service_manager(self):
        """systemd expands $VAR and ${VAR} in arguments and reads "$$" as one "$"."""
        with mock.patch.object(helper.os.path, "realpath", side_effect=lambda p: p):
            argv = helper.build([*self.run_args(), *DOLLAR_ARGS], CONFIG)
        sent = argv[argv.index("--") + 1:]
        self.assertEqual(sent[:5], ["php", "wp-cli.phar", "option", "get", "home"])
        self.assertEqual(sent[5:], ["echo $$x;", "$$HOME", "$${HOME}", "a$$$$b", "$$", "plain"])

    def test_run_leaves_the_program_path_and_environment_values_alone(self):
        """systemd runs the path and stores the values as given; escaping would change them."""
        args = self.run_args()
        args[args.index("--"):] = ["--env", "PRICE=$5", "--", "/opt/a$b/php", "$c"]
        with mock.patch.object(helper.os.path, "realpath", side_effect=lambda p: p):
            argv = helper.build(args, CONFIG)
        self.assertIn("--setenv=PRICE=$5", argv)
        self.assertEqual(argv[-3:], ["--", "/opt/a$b/php", "$$c"])

    def test_a_real_service_manager_returns_the_original_arguments(self):
        # selftest passes a minimal environment; systemd-run needs these two keys.
        environment = user_manager_environment()
        base = ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "--collect",
                "--setenv=PRICE=$5", "--"]
        if shutil.which("systemd-run") is None or run_test_process(
                [*base, "true"], env=environment, capture_output=True).returncode != 0:
            self.skipTest("no systemd user manager")
        show = [sys.executable, "-c", "import json,os,sys; "
                "print(json.dumps([os.environ['PRICE'], *sys.argv[1:]]))"]
        sent = [*DOLLAR_ARGS, "", "$$$", "${HOME}$USER"]
        done = run_test_process([*base, *helper.literal_args([*show, *sent])],
                                env=environment, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), ["$5", *sent])

    def test_run_binds_a_symlinked_root_at_both_paths_and_hides_host_sockets(self):
        config = {**CONFIG, "allowed_roots": ["/home/alim/sandbox"]}
        real = {"/home/alim/sandbox": "/data/sandbox"}
        with mock.patch.object(helper.os.path, "realpath", side_effect=lambda p: real.get(p, p)):
            argv = helper.bind_properties(config)
        self.assertIn("--property=BindPaths=/data/sandbox", argv)
        self.assertIn("--property=BindPaths=/data/sandbox:/home/alim/sandbox", argv)
        self.assertIn("--property=TemporaryFileSystem=/run", argv)
        hidden = next(item for item in argv if item.startswith("--property=InaccessiblePaths="))
        self.assertIn("-/var/lib/tailscale", hidden)

    def test_run_refuses_an_allowed_root_that_cannot_be_bound(self):
        config = {**CONFIG, "allowed_roots": ["/home/alim/my sandbox"]}
        with mock.patch.object(helper.os.path, "realpath", side_effect=lambda p: p):
            with self.assertRaises(helper.HelperError) as caught:
                helper.build(self.run_args(cwd="/home/alim/my sandbox/wp"), config)
        self.assertEqual(caught.exception.code, helper.EXIT_CONFIG)

    def test_run_refuses_paths_outside_the_allowed_roots(self):
        with self.assertRaises(helper.HelperError):
            helper.build(self.run_args(cwd="/etc"), CONFIG)
        with self.assertRaises(helper.HelperError):
            helper.build(self.run_args(cwd="/home/alim/sandbox-other"), CONFIG)

    def test_run_follows_symlinks_before_the_root_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory, "root")
            root.mkdir()
            Path(directory, "outside").mkdir()
            Path(root, "link").symlink_to(Path(directory, "outside"))
            config = {**CONFIG, "allowed_roots": [str(root)]}
            with self.assertRaises(helper.HelperError):
                helper.build(self.run_args(cwd=str(root / "link")), config)

    def test_run_validates_unit_timeout_env_and_options(self):
        bad = (
            self.run_args(unit="sshd"),
            self.run_args(unit="sandbox-rexenv-run-../x"),
            self.run_args(timeout="0"),
            self.run_args(timeout="90000"),
            self.run_args(timeout="ten"),
            self.run_args(cwd=None),
            [*self.run_args()[:-6], "--env", "PATH=/tmp", "--", "php"],
            [*self.run_args()[:-6], "--env", "lower=1", "--", "php"],
            [*self.run_args()[:-6], "--property", "User=root", "--", "php"],
            self.run_args()[:-6],
            self.run_args()[:-5] + ["\x00"],
        )
        for argv in bad:
            with self.subTest(argv=argv), self.assertRaises(helper.HelperError):
                helper.build(argv, CONFIG)

    def test_tool_paths_must_live_under_the_tool_roots(self):
        args = self.run_args()
        args[1:1] = ["--path", "/usr/local/sbin"]
        with self.assertRaises(helper.HelperError):
            helper.build(args, CONFIG)


class TestConfigAndCaller(unittest.TestCase):
    def write(self, directory, value, mode=0o644):
        path = Path(directory, "helper.json")
        path.write_text(json.dumps(value))
        os.chmod(path, mode)
        return path

    def test_config_must_be_root_owned_and_not_writable_by_others(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(directory, CONFIG)
            if os.geteuid() != 0:
                with self.assertRaises(helper.HelperError):
                    helper.load_config(path)
            with mock.patch.object(Path, "lstat", return_value=os.stat_result(
                    (0o100666, 0, 0, 1, 0, 0, 0, 0, 0, 0))):
                with self.assertRaises(helper.HelperError):
                    helper.load_config(path)

    def test_complete_root_owned_config_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(directory, CONFIG)
            with mock.patch.object(Path, "lstat", return_value=os.stat_result(
                    (0o100644, 0, 0, 1, 0, 0, 0, 0, 0, 0))):
                self.assertEqual(helper.load_config(path)["user"], "sandbox-rex")
                path.write_text(json.dumps({**CONFIG, "allowed_roots": ["relative"]}))
                with self.assertRaises(helper.HelperError):
                    helper.load_config(path)
                path.write_text(json.dumps({"user": "x"}))
                with self.assertRaises(helper.HelperError):
                    helper.load_config(path)

    def test_only_the_controller_user_may_call(self):
        helper.check_caller(CONFIG, {"SUDO_USER": "alim"})
        for environ in ({}, {"SUDO_USER": "miu"}):
            with self.subTest(environ=environ), self.assertRaises(helper.HelperError):
                helper.check_caller(CONFIG, environ)

    def test_main_refuses_without_root_and_runs_nothing(self):
        with mock.patch.object(helper.os, "geteuid", return_value=1000), \
                mock.patch.object(helper.subprocess, "call") as call, \
                mock.patch("sys.stderr"):
            self.assertEqual(helper.main(["rex", "site", "list"]), helper.EXIT_USAGE)
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
