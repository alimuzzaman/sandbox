"""The RexEnv client talks only to the fixed helper, through sudo -n."""

import json
import subprocess
import unittest
from unittest import mock

from sandbox.runtimes.rexenv.client import RexClient, RexError, php_paths, run_unit_name


def completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class TestPhpPaths(unittest.TestCase):
    def test_picks_the_newest_build_of_the_site_version(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            for name in ("php-8.3.9", "php-8.3.36", "php-8.2.50", "php-fpm-8.3.40", "php-8.3.37"):
                Path(root, name).mkdir()
            for name in ("php-8.3.9", "php-8.3.36", "php-8.2.50"):
                Path(root, name, "php").write_text("")
            # php-8.3.37 has no php binary and the fpm build is not a CLI.
            self.assertEqual(php_paths("8.3", root=root), (str(Path(root, "php-8.3.36")),))
            self.assertEqual(php_paths("8.2", root=root), (str(Path(root, "php-8.2.50")),))
            with self.assertRaises(RexError) as caught:
                php_paths("7.4", root=root)
            self.assertEqual(caught.exception.code, "rexenv_php_unavailable")
            with self.assertRaises(RexError):
                php_paths("8.3", root=str(Path(root, "missing")))
            # No RexEnv installed here: nothing to add, the host's PATH stays.
            with mock.patch("sandbox.runtimes.rexenv.client.HELPER_CONFIG",
                            str(Path(root, "no-helper.json"))):
                self.assertEqual(php_paths("8.3"), ())
            # Installed: the builds are found under the configured home.
            config = Path(root, "helper.json")
            config.write_text(json.dumps({"home": root}))
            Path(root, ".local", "share", "rexenv", "bin", "php-8.3.1").mkdir(parents=True)
            Path(root, ".local", "share", "rexenv", "bin", "php-8.3.1", "php").write_text("")
            with mock.patch("sandbox.runtimes.rexenv.client.HELPER_CONFIG", str(config)):
                self.assertEqual(php_paths("8.3"),
                                 (str(Path(root, ".local", "share", "rexenv", "bin", "php-8.3.1")),))
                with self.assertRaises(RexError) as caught:
                    php_paths("8.1")
                self.assertEqual(caught.exception.code, "rexenv_php_unavailable")


class TestRexClient(unittest.TestCase):
    def client(self, *results):
        runner = mock.Mock(side_effect=list(results))
        return RexClient(helper="/h", runner=runner), runner

    def test_rex_calls_the_helper_and_parses_json(self):
        client, runner = self.client(completed(stdout='{"sites": []}'))
        self.assertEqual(client.rex("site", "list"), {"sites": []})
        argv = runner.call_args.args[0]
        self.assertEqual(argv, ["sudo", "-n", "/h", "rex", "--timeout", "120", "--",
                                "site", "list"])
        self.assertTrue(runner.call_args.kwargs["start_new_session"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 135)

    def test_rex_failures_have_stable_codes(self):
        cases = (
            (completed(1, stderr="sudo: a password is required"), "rexenv_not_installed"),
            (completed(78, stderr="sandbox-rexenv-helper: helper config missing"),
             "rexenv_misconfigured"),
            (completed(64, stderr="sandbox-rexenv-helper: rex stop acts on the whole instance"),
             "rexenv_refused"),
            (completed(1, stderr="rex: site not found"), "rexenv_failed"),
            (completed(2, stderr="rex: RexEnv is not running"), "rexenv_not_running"),
            (completed(0, stdout="not json"), "rexenv_bad_reply"),
        )
        for result, code in cases:
            client, _ = self.client(result)
            with self.subTest(code=code), self.assertRaises(RexError) as caught:
                client.rex("site", "info", "x")
            self.assertEqual(caught.exception.code, code)

    def test_run_passes_unit_timeout_cwd_env_and_paths(self):
        client, runner = self.client(completed(0, stdout="http://demo\n"))
        result = client.run("job-1", ["php", "wp", "option", "get", "home"],
                            cwd="/w", timeout=60, env={"WP_CLI_CACHE_DIR": "/c"},
                            paths=["/opt/php/bin"])
        argv = runner.call_args.args[0]
        self.assertEqual(argv[:4], ["sudo", "-n", "/h", "run"])
        self.assertIn(result.unit, argv)
        for pair in (["--timeout", "60"], ["--cwd", "/w"], ["--path", "/opt/php/bin"],
                     ["--env", "WP_CLI_CACHE_DIR=/c"]):
            index = argv.index(pair[0])
            self.assertEqual(argv[index:index + 2], pair)
        self.assertEqual(argv[-6:], ["--", "php", "wp", "option", "get", "home"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 90)
        self.assertEqual((result.returncode, result.stdout), (0, "http://demo\n"))

    def test_run_returns_child_failures_but_raises_helper_refusals(self):
        client, _ = self.client(completed(64, stderr="usage: wp"))
        self.assertEqual(client.run("k", ["wp"], cwd="/w", timeout=5).returncode, 64)
        client, _ = self.client(completed(64, stderr="sandbox-rexenv-helper: path is outside"))
        with self.assertRaises(RexError):
            client.run("k", ["wp"], cwd="/w", timeout=5)
        client, _ = self.client(completed(1, stderr="sudo: a password is required"))
        with self.assertRaises(RexError):
            client.run("k", ["wp"], cwd="/w", timeout=5)

    def test_a_run_that_times_out_stops_its_unit(self):
        client, runner = self.client(subprocess.TimeoutExpired("x", 1), completed(0))
        with self.assertRaises(RexError) as caught:
            client.run("k", ["sleep", "100"], cwd="/w", timeout=1)
        self.assertEqual(caught.exception.code, "rexenv_timeout")
        stop = runner.call_args.args[0]
        self.assertEqual(stop[3:], ["stop-run", run_unit_name("k")])

    def test_unit_names_are_stable_and_helper_safe(self):
        import re
        name = run_unit_name("Job/../ABC 1")
        self.assertEqual(name, run_unit_name("Job/../ABC 1"))
        self.assertNotEqual(name, run_unit_name("Job/../ABC 2"))
        self.assertRegex(name, r"\Asandbox-rexenv-run-[a-z0-9][a-z0-9-]{0,62}\Z")
        self.assertTrue(re.fullmatch(r"sandbox-rexenv-run-[a-z0-9][a-z0-9-]{0,62}",
                                     run_unit_name("x" * 200)))


if __name__ == "__main__":
    unittest.main()
