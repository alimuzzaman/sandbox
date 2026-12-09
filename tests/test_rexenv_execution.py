"""wp-cli, eval, exec, composer and PHPUnit run only through RexClient.run.

docs/research/rexenv-runtime.md section 1: every command runs inside the
instance with an explicit key, cwd and timeout, and an interrupted caller
stops the unit.
"""

import subprocess
import unittest
from unittest import mock

from sandbox.runtimes.rexenv import execution
from sandbox.runtimes.rexenv.binding import BindingError, RexEnvBinding, pending_binding
from sandbox.runtimes.rexenv.client import RexClient, RexError, RunResult, run_unit_name

URL = "http://demo.localhost:28088"
BOUND = RexEnvBinding(native_name="sb-demo.rex", canonical_url=URL, php_version="8.2",
                      site_id="42")


_NO_REXENV = mock.patch("sandbox.runtimes.rexenv.client._installed_config", return_value=None)


def setUpModule():
    # Independent of any RexEnv installed on the machine running the tests.
    _NO_REXENV.start()


def tearDownModule():
    _NO_REXENV.stop()


class RecordingClient:
    def __init__(self, *, db_name="wp_site", returncode=0, raises=None):
        self.runs = []
        self.stops = []
        self.db_name = db_name
        self.returncode = returncode
        self.raises = raises

    def run(self, key, argv, *, cwd, timeout, env=None, paths=()):
        self.runs.append({"key": key, "argv": list(argv), "cwd": cwd, "timeout": timeout,
                          "env": dict(env or {}), "paths": tuple(paths)})
        if self.raises is not None:
            raise self.raises
        stdout = self.db_name + "\n" if argv[-2:] == ["get", "DB_NAME"] else "ok\n"
        return RunResult(self.returncode, stdout, "", run_unit_name(key))

    def stop(self, unit):
        self.stops.append(unit)
        return True


class TestCommands(unittest.TestCase):
    def test_wp_cli_runs_wp_with_path_in_the_docroot(self):
        client = RecordingClient()
        result = execution.wp_cli(client, BOUND, "/srv/wp", ["option", "get", "home"],
                                  key="k1", env={"WP_CLI_CACHE_DIR": "/c"},
                                  paths=["/opt/php/bin"])
        self.assertEqual(client.runs, [{
            "key": "k1", "argv": ["wp", "--path=/srv/wp", "option", "get", "home"],
            "cwd": "/srv/wp", "timeout": 120, "env": {"WP_CLI_CACHE_DIR": "/c"},
            "paths": ("/opt/php/bin",)}])
        self.assertEqual((result.returncode, result.unit), (0, run_unit_name("k1")))

    def test_eval_php_goes_through_wp_eval(self):
        client = RecordingClient()
        execution.eval_php(client, BOUND, "/srv/wp", "echo home_url();", key="k2", timeout=30)
        self.assertEqual(client.runs[0]["argv"],
                         ["wp", "--path=/srv/wp", "eval", "echo home_url();"])
        self.assertEqual(client.runs[0]["timeout"], 30)

    def test_exec_cmd_uses_the_given_cwd_env_and_paths(self):
        client = RecordingClient()
        execution.exec_cmd(client, BOUND, "/srv/project", ["npm", "ci"], key="k3",
                           env={"CI": "1"}, paths=["/opt/node/bin"])
        run = client.runs[0]
        self.assertEqual((run["argv"], run["cwd"], run["timeout"], run["env"], run["paths"]),
                         (["npm", "ci"], "/srv/project", 300, {"CI": "1"}, ("/opt/node/bin",)))

    def test_runs_put_the_site_rexenv_php_before_other_paths(self):
        client = RecordingClient()
        with mock.patch.object(execution, "php_paths", return_value=("/rex/php-8.3.36",)) as php:
            execution.exec_cmd(client, BOUND, "/srv/project", ["php", "-v"], key="k5",
                               paths=["/opt/node/bin"])
            execution.wp_cli(client, BOUND, "/srv/wp", ["core", "version"], key="k6")
        php.assert_called_with(BOUND.php_version)
        self.assertEqual([run["paths"] for run in client.runs],
                         [("/rex/php-8.3.36", "/opt/node/bin"), ("/rex/php-8.3.36",)])

    def test_composer_runs_in_the_project(self):
        client = RecordingClient()
        execution.composer(client, BOUND, "/srv/project", ["install", "--no-interaction"],
                           key="k4")
        run = client.runs[0]
        self.assertEqual((run["argv"], run["cwd"], run["timeout"]),
                         (["composer", "install", "--no-interaction"], "/srv/project", 600))

    def test_invalid_requests_are_refused_before_any_run(self):
        client = RecordingClient()
        cases = (
            lambda: execution.wp_cli(client, BOUND, "relative", ["x"], key="k"),
            lambda: execution.wp_cli(client, BOUND, "/w", [], key="k"),
            lambda: execution.wp_cli(client, BOUND, "/w", "option get", key="k"),
            lambda: execution.wp_cli(client, BOUND, "/w", ["a\x00b"], key="k"),
            lambda: execution.wp_cli(client, BOUND, "/w", ["x"], key=""),
            lambda: execution.exec_cmd(client, BOUND, "/w", ["x"], key="k", timeout=0),
            lambda: execution.exec_cmd(client, BOUND, "/w", ["x"], key="k", timeout=True),
            lambda: execution.eval_php(client, BOUND, "/w", "  ", key="k"),
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(execution.ExecutionRefused):
                case()
        self.assertEqual(client.runs, [])

    def test_pending_binding_refuses_before_any_run(self):
        client = RecordingClient()
        pending = pending_binding("demo", php_version="8.2", canonical=URL, operation_id="op")
        with self.assertRaises(BindingError) as caught:
            execution.wp_cli(client, pending, "/w", ["option", "get", "home"], key="k")
        self.assertEqual(caught.exception.code, "binding_pending")
        self.assertEqual(client.runs, [])


class TestRunTests(unittest.TestCase):
    def test_creates_a_separate_test_schema_then_runs_phpunit(self):
        client = RecordingClient()
        result = execution.run_tests(client, BOUND, "/srv/project", "/srv/wp",
                                     test_db_name="wp_tests_demo", key="t1",
                                     env={"WP_TESTS_DIR": "/srv/suite"})
        argvs = [run["argv"] for run in client.runs]
        self.assertEqual(argvs, [
            ["wp", "--path=/srv/wp", "config", "get", "DB_NAME"],
            ["wp", "--path=/srv/wp", "db", "query",
             "CREATE DATABASE IF NOT EXISTS `wp_tests_demo`"],
            ["phpunit"],
        ])
        phpunit = client.runs[-1]
        self.assertEqual((phpunit["key"], phpunit["cwd"], phpunit["timeout"]),
                         ("t1", "/srv/project", 900))
        self.assertEqual(phpunit["env"], {"WP_TESTS_DIR": "/srv/suite",
                                          "WP_TESTS_DB_NAME": "wp_tests_demo",
                                          "WP_CORE_DIR": "/srv/wp"})
        self.assertEqual(len({run["key"] for run in client.runs}), 3)
        self.assertEqual(result.unit, run_unit_name("t1"))

    def test_custom_phpunit_argv(self):
        client = RecordingClient()
        execution.run_tests(client, BOUND, "/p", "/w", test_db_name="wp_tests",
                            argv=["php", "vendor/bin/phpunit", "--filter", "Foo"], key="t2")
        self.assertEqual(client.runs[-1]["argv"],
                         ["php", "vendor/bin/phpunit", "--filter", "Foo"])

    def test_refuses_the_site_database_and_system_schemas(self):
        client = RecordingClient(db_name="wp_site")
        with self.assertRaises(execution.ExecutionRefused) as caught:
            execution.run_tests(client, BOUND, "/p", "/w", test_db_name="WP_SITE", key="t3")
        self.assertEqual(caught.exception.code, "test_db_is_site_db")
        self.assertEqual(len(client.runs), 1)
        for name in ("mysql", "sys", "bad-name", "x;drop", "a" * 65, ""):
            other = RecordingClient()
            with self.subTest(name=name), self.assertRaises(execution.ExecutionRefused):
                execution.run_tests(other, BOUND, "/p", "/w", test_db_name=name, key="t4")
            self.assertEqual(other.runs, [])

    def test_failed_schema_creation_stops_before_phpunit(self):
        client = RecordingClient(returncode=1)
        with self.assertRaises(RexError):
            execution.run_tests(client, BOUND, "/p", "/w", test_db_name="wp_tests", key="t5")
        self.assertEqual(len(client.runs), 1)


class TestCancellation(unittest.TestCase):
    def test_interruption_stops_the_unit_and_propagates(self):
        for exc in (KeyboardInterrupt(), SystemExit(1), RuntimeError("boom")):
            client = RecordingClient(raises=exc)
            with self.subTest(exc=type(exc).__name__), self.assertRaises(type(exc)):
                execution.exec_cmd(client, BOUND, "/w", ["sleep", "999"], key="job-9")
            self.assertEqual(client.stops, [run_unit_name("job-9")])

    def test_client_errors_are_not_stopped_twice(self):
        client = RecordingClient(raises=RexError("rexenv_timeout", "late"))
        with self.assertRaises(RexError):
            execution.exec_cmd(client, BOUND, "/w", ["sleep", "999"], key="job-8")
        self.assertEqual(client.stops, [])

    def test_real_client_timeout_stops_the_unit_through_the_helper(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[3] == "run":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 0, "", "")

        client = RexClient(helper="/h", runner=runner)
        with self.assertRaises(RexError) as caught:
            execution.wp_cli(client, BOUND, "/srv/wp", ["cron", "event", "run", "--all"],
                             key="job-7", timeout=5)
        self.assertEqual(caught.exception.code, "rexenv_timeout")
        unit = run_unit_name("job-7")
        self.assertEqual(calls[-1], ["sudo", "-n", "/h", "stop-run", unit])
        run_argv = calls[0]
        self.assertEqual(run_argv[run_argv.index("--cwd") + 1], "/srv/wp")
        self.assertEqual(run_argv[run_argv.index("--timeout") + 1], "5")

    def test_real_client_interrupt_during_run_stops_the_unit(self):
        runner = mock.Mock(side_effect=[KeyboardInterrupt(),
                                        subprocess.CompletedProcess([], 0, "", "")])
        client = RexClient(helper="/h", runner=runner)
        with self.assertRaises(KeyboardInterrupt):
            execution.composer(client, BOUND, "/srv/project", ["install"], key="job-6")
        self.assertEqual(runner.call_args_list[-1].args[0],
                         ["sudo", "-n", "/h", "stop-run", run_unit_name("job-6")])


if __name__ == "__main__":
    unittest.main()
