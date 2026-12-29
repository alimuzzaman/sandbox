"""Unit tests for the e2e multi-worker runner (docs/ci-e2e-runner-spec.md §2).

Stdlib `unittest` only, no docker — pure config-discovery / convention-
detection logic. Run from the repo root:

    .cli-venv/bin/python -m unittest discover -s tests -v
"""
import csv
import sys
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sandbox.commands.e2e as e2e  # noqa: E402
from sandbox import e2e_toolchain  # noqa: E402
from sandbox.resources.network_capacity import evaluate_network_capacity  # noqa: E402
from sandbox.transports.remote_jobs import RemoteJobAdmissionError  # noqa: E402


class TestFindPlaywrightConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_finds_config_at_root(self):
        (self.root / "playwright.config.js").write_text("module.exports = {}")
        found = e2e._find_playwright_config(self.root)
        self.assertEqual(found, self.root / "playwright.config.js")

    def test_finds_config_under_tests_subdir(self):
        # Templately's real layout: tests/playwright.config.js, not at root.
        (self.root / "tests").mkdir()
        (self.root / "tests" / "playwright.config.js").write_text("module.exports = {}")
        found = e2e._find_playwright_config(self.root)
        self.assertEqual(found, self.root / "tests" / "playwright.config.js")

    def test_explicit_override_wins(self):
        (self.root / "tests").mkdir()
        (self.root / "tests" / "playwright.config.js").write_text("module.exports = {}")
        (self.root / "custom.config.js").write_text("module.exports = {}")
        found = e2e._find_playwright_config(self.root, explicit="custom.config.js")
        self.assertEqual(found, self.root / "custom.config.js")

    def test_none_when_missing(self):
        self.assertIsNone(e2e._find_playwright_config(self.root))


class TestDetectWpEnvPortConvention(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_detects_wp_env_url_require(self):
        # Mirrors Templately's real tests/playwright.config.js.
        cfg = self.root / "playwright.config.js"
        cfg.write_text(
            "const { resolveWpEnvConfig } = require('./e2e/utils/wp-env-url');\n"
            "module.exports = {};\n"
        )
        self.assertTrue(e2e._detect_wp_env_port_convention(cfg))

    def test_no_false_positive_on_ordinary_config(self):
        cfg = self.root / "playwright.config.js"
        cfg.write_text("module.exports = { use: { baseURL: process.env.BASE_URL } };\n")
        self.assertFalse(e2e._detect_wp_env_port_convention(cfg))


class TestWriteWpEnvPort(unittest.TestCase):
    def test_writes_expected_shape(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            entry = {"url": "https://x.tst", "login_url": "https://x.tst/?a=1",
                     "instance": "proj-e2e-w0"}
            e2e._write_wp_env_port(root, entry)
            data = json.loads((root / ".wp-env-port").read_text())
            self.assertEqual(data["baseUrl"], "https://x.tst")
            self.assertEqual(data["loginUrl"], "https://x.tst/?a=1")
            self.assertEqual(data["runtime"], "sandbox")
            self.assertEqual(data["instance"], "proj-e2e-w0")


class TestShardReadiness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = self.root / "playwright.config.js"
        self.config.write_text("module.exports = {}\n")
        self.entry = {"url": "https://fixture.tst", "wordpress_port": 8080,
                      "instance": "fixture-e2e-w0"}
        self.spec = {"index": 0, "total": 1}

    def tearDown(self):
        self._tmp.cleanup()

    def test_unreachable_canonical_url_fails_before_playwright(self):
        with patch.object(e2e, "_wait_reachable", return_value=False), \
                patch.object(e2e.subprocess, "run") as run:
            result = e2e._run_shard(
                self.entry, self.spec, self.root, self.config, None, [], 60, False,
            )
        self.assertEqual(result["status"], "failed")
        self.assertIn("canonical instance URL", result["error"])
        run.assert_not_called()

    def test_reachable_canonical_url_allows_playwright_and_retains_output(self):
        completed = SimpleNamespace(returncode=1, stdout="stdout", stderr="stderr")
        with patch.object(e2e, "_wait_reachable", return_value=True) as ready, \
                patch.object(e2e.subprocess, "run", return_value=completed):
            result = e2e._run_shard(
                self.entry, self.spec, self.root, self.config, None, [], 60, False,
            )
        ready.assert_called_once_with(self.entry, timeout=30)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["output"], "stdout\nstderr")


class TestDurableRemoteE2EShards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = self.root / "playwright.config.js"
        self.config.write_text("module.exports = {}\n")
        self.target = SimpleNamespace(project_root=str(self.root), remote_name="vps",
                                      workspace_label="e2e-dev",
                                      sources={"identity": "project:e2e"})
        self.args = SimpleNamespace(concurrency=2, grep="smoke", keep_on_fail=True,
                                    strict_provision=True, passthrough=["--", "--headed"])

    def tearDown(self):
        self._tmp.cleanup()

    def test_remote_submission_assigns_one_isolated_leaf_per_shard(self):
        submissions = e2e._remote_shard_submissions(
            target=self.target, config_path=self.config, root_path=self.root,
            workers=3, timeout=120, args=self.args,
        )
        self.assertEqual(len(submissions), 3)
        self.assertEqual(len({item.workspace_label for item in submissions}), 3)
        self.assertTrue(all(item.workspace_mode == "isolated" for item in submissions))
        self.assertEqual({item.project_identity for item in submissions}, {"project:e2e"})
        self.assertEqual(
            {item.source.identity for item in submissions},
            {"sha256:" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()},
        )
        for index, submission in enumerate(submissions):
            self.assertEqual(submission.argv[0:7],
                             ("sb", "e2e", "--local", "--project-dir", ".", "--workers", "1"))
            self.assertIn(str(index), submission.argv)
            self.assertIn("3", submission.argv)
            self.assertIn("--shard-index", submission.argv)
            self.assertIn("--shard-total", submission.argv)
            self.assertIn("--headed", submission.argv)

    def test_remote_shards_resolve_workspace_execution_policy_before_submission(self):
        self.target.runtime_policy = {
            "executionProfiles": {"verify": {
                "timeoutSeconds": 123, "stallSeconds": 12, "cancelGraceSeconds": 13,
                "cancelOnStall": True, "cleanup": "ephemeral",
            }},
            "workspaces": {"e2e-dev": {"executionProfile": "verify"}},
        }
        submissions = e2e._remote_shard_submissions(
            target=self.target, config_path=self.config, root_path=self.root,
            workers=2, timeout=None, args=self.args,
        )

        self.assertEqual({(item.deadline_seconds, item.stall_seconds, item.cancel_grace_seconds,
                          item.cancel_on_stall, item.cleanup_policy) for item in submissions},
                         {(123, 12, 13, True, "ephemeral")})
        self.assertEqual({item.execution_policy_provenance["execution_profile"] for item in submissions},
                         {"workspace"})
        self.assertTrue(all("123" in item.argv for item in submissions))
        with self.assertRaises(SystemExit):
            e2e._remote_shard_submissions(
                target=self.target, config_path=self.config, root_path=self.root,
                workers=2, timeout=0, args=self.args,
            )

    def test_single_shard_specs_keep_original_playwright_partition(self):
        self.assertEqual(e2e._shard_specs(4, 2, 4),
                         [{"label": "e2e-w2", "index": 2, "total": 4}])
        with self.assertRaisesRegex(ValueError, "together"):
            e2e._shard_specs(2, 0, None)
        with self.assertRaisesRegex(ValueError, "within"):
            e2e._shard_specs(2, 2, 2)

    def test_remote_coordinator_submits_matrix_parent_not_opaque_wrapper(self):
        captured = []

        class Transport:
            def __init__(self, **_kwargs):
                pass

            def submit_many(self, submissions):
                captured.extend(submissions)
                return {"ok": True, "kind": "matrix", "parent_job_id": "parent-1",
                        "children": [{"job_id": "child-1"}, {"job_id": "child-2"}]}

        args = SimpleNamespace(project_dir=str(self.root), playwright_config=None,
                               local=False, remote="vps", workspace=None, timeout=120,
                               workers=2, concurrency=None, grep=None, keep_on_fail=False,
                               strict_provision=False, passthrough=[], json=True,
                               shard_index=None, shard_total=None)
        with patch.object(e2e, "_core", return_value=SimpleNamespace(
                load_project_config=lambda _path: {"root": str(self.root)})), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: SimpleNamespace(
                        kind="remote", project_root=str(self.root), remote_name="vps",
                        workspace_label="e2e-dev", sources={"identity": "project:e2e"})),
                }), \
                patch("sandbox.core._remote.ssh_run", side_effect=AssertionError("no caller Node probe")), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport):
            output = StringIO()
            with redirect_stdout(output):
                e2e.cmd_e2e({}, args)
        payload = __import__("json").loads(output.getvalue())
        self.assertEqual(payload["parent_job_id"], "parent-1")
        self.assertEqual(payload["workers"], 2)
        self.assertEqual(len(captured), 2)

    def test_remote_config_outside_checkout_is_refused_before_anything_is_sent(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        config_path = Path(outside.name) / "playwright.config.js"
        config_path.write_text("module.exports = {};\n")
        args = SimpleNamespace(project_dir=str(self.root), playwright_config=str(config_path),
                               local=False, remote="vps", workspace=None, timeout=120,
                               workers=1, concurrency=None, grep=None, keep_on_fail=False,
                               strict_provision=False, passthrough=[], json=True,
                               shard_index=None, shard_total=None)
        with patch.object(e2e, "_core", return_value=SimpleNamespace(
                load_project_config=lambda _path: {"root": str(self.root)})), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: SimpleNamespace(
                        kind="remote", project_root=str(self.root), remote_name="vps",
                        workspace_label="e2e-dev", sources={"identity": "project:e2e"})),
                }), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport",
                      side_effect=AssertionError("nothing may be sent")):
            output = StringIO()
            with redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
                e2e.cmd_e2e({}, args)
        self.assertEqual(stopped.exception.code, 1)
        payload = __import__("json").loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "playwright_config_outside_project")

    def test_remote_capacity_admission_is_rethrown_for_the_cli_boundary(self):
        decision = evaluate_network_capacity({"status": "partial"}, remote_name="vps")
        admission = RemoteJobAdmissionError(decision)

        class Transport:
            def __init__(self, **_kwargs):
                pass

            def submit_many(self, _submissions):
                raise admission

        args = SimpleNamespace(project_dir=str(self.root), playwright_config=None,
                               local=False, remote="vps", workspace=None, timeout=120,
                               workers=2, concurrency=None, grep=None, keep_on_fail=False,
                               strict_provision=False, passthrough=[], json=True,
                               shard_index=None, shard_total=None)
        with patch.object(e2e, "_core", return_value=SimpleNamespace(
                load_project_config=lambda _path: {"root": str(self.root)})), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: SimpleNamespace(
                        kind="remote", project_root=str(self.root), remote_name="vps",
                        workspace_label="e2e-dev", sources={"identity": "project:e2e"})),
                }), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport):
            with self.assertRaises(RemoteJobAdmissionError) as raised:
                e2e.cmd_e2e({}, args)
        self.assertIs(raised.exception, admission)

    def test_cmd_e2e_disallows_inferred_remote(self):
        captured_requests = []

        def fake_resolve(req):
            captured_requests.append(req)
            return SimpleNamespace(
                kind="local", project_root=str(self.root), remote_name=None,
                workspace_label=None, sources={"identity": "project:e2e"},
            )

        args = SimpleNamespace(project_dir=str(self.root), playwright_config=None,
                               local=False, remote=None, workspace=None, timeout=120,
                               workers=2, concurrency=None, grep=None, keep_on_fail=False,
                               strict_provision=False, passthrough=[], json=True,
                               shard_index=None, shard_total=None)

        with patch.object(e2e, "_core", return_value=SimpleNamespace(
                load_project_config=lambda _path: {"root": str(self.root)})), \
                patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=fake_resolve),
                }), \
                patch.object(e2e, "_playwright_browser_preflight", return_value={"code": "mock_err", "message": "err"}):
            with self.assertRaises(SystemExit):
                e2e.cmd_e2e({}, args)

        self.assertEqual(len(captured_requests), 1)
        req = captured_requests[0]
        self.assertFalse(req.allow_inferred_remote, "e2e must not infer remote when local/remote omitted")
        self.assertFalse(req.local)
        self.assertIsNone(req.remote)
        self.assertEqual(req.required_capability, "job.exec")



class TestAggregateResult(unittest.TestCase):
    def test_failed_worker_retains_bounded_diagnostic_output(self):
        report = e2e._aggregate_result({
            "ok": False,
            "concurrency": 2,
            "units": [{
                "label": "e2e-w0",
                "status": "failed",
                "error": None,
                "provision": {"url": "http://localhost:8080"},
                "result": {"exit_code": 1, "output": "playwright failure"},
            }],
        }, 1)

        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["by_worker"][0]["output"], "playwright failure")


class TestManagedPlaywright(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.scratch = self.root / ".sandbox-e2e-test"
        self.scratch.mkdir()
        self.job_id = "a" * 32
        self.public_ca = b"-----BEGIN CERTIFICATE-----\nY2VydA==\n-----END CERTIFICATE-----\n"
        self.runner = e2e_toolchain.ManagedPlaywright(self.root, self.scratch, self.job_id, 25,
                                                     sandbox_caddy=True)

    @patch("sandbox.e2e_toolchain.exec_docker")
    def test_prepares_locked_dependencies_before_running_the_correct_shard(self, docker):
        (self.root / "package-lock.json").touch()
        docker.return_value = SimpleNamespace(returncode=0, termination_reason=None,
                                              stdout="playwright passed", stderr="")
        self.assertIsNone(self.runner.prepare())
        with patch.object(e2e, "_wait_reachable", return_value=True):
            report = e2e._run_shard(
                {"url": "http://localhost:42080"}, {"index": 1, "total": 3}, self.root,
                self.root / "playwright.config.js", "checkout path", [], 25, False, self.runner)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["output"], "playwright passed")
        (prepare, shard) = docker.call_args_list
        for call in (prepare, shard):
            self.assertIn(e2e_toolchain.IMAGE, call.args)
            self.assertIn(f"sandbox.job.cleanup={self.job_id}", call.args)
            self.assertEqual(call.args[call.args.index("--mount") + 1], f"type=bind,source={self.root},target=/work")
            self.assertLessEqual(call.kwargs["timeout"], 25)
        self.assertNotIn("--network=host", prepare.args)
        self.assertEqual(prepare.args[-5:], ("npm", "ci", "--include=dev", "--no-audit", "--no-fund"))
        self.assertIn("--network=host", shard.args)
        self.assertIn("WP_BASE_URL=http://localhost:42080", shard.args)
        self.assertFalse(any(arg.startswith("NODE_EXTRA_CA_CERTS=") for arg in shard.args))
        self.assertEqual(shard.args[-8:], ("npx", "--no-install", "playwright", "test", "--shard=2/3",
                                           "--config=playwright.config.js", "--grep", "checkout path"))

    def test_sandbox_caddy_https_uses_one_public_ca_in_a_temporary_home(self):
        ca_root = self.root / "ca root"
        ca_root.mkdir()
        (ca_root / "rootCA.pem").write_bytes(self.public_ca)
        url = "https://fixture.tst"
        homes = []

        def docker(*args, **_options):
            mount = next(arg for arg in args if "target=/sandbox-e2e-home" in arg)
            fields = dict(field.split("=", 1) for field in next(csv.reader([mount])))
            home = Path(fields["source"])
            homes.append(home)
            self.assertTrue((home / ".pki/nssdb").is_dir())
            self.assertEqual((home / "rootCA.pem").read_bytes(), self.public_ca)
            self.assertIn("HOME=/sandbox-e2e-home", args)
            self.assertIn("NODE_EXTRA_CA_CERTS=/sandbox-e2e-home/rootCA.pem", args)
            self.assertIn(f"WP_BASE_URL={url}", args)
            self.assertFalse(any("ignore-certificate" in arg or "NODE_TLS_REJECT_UNAUTHORIZED" in arg
                                 for arg in args))
            return SimpleNamespace(returncode=0, termination_reason=None, stdout="passed", stderr="")

        with patch.object(self.runner, "_certificate_tool", side_effect=[str(ca_root), "", ""]) as tool, \
             patch.object(e2e_toolchain, "exec_docker", side_effect=docker), \
             patch.object(e2e, "_wait_reachable", return_value=True):
            result = e2e._run_shard(
                {"url": url, "domain": "fixture.tst", "server": "nginx"},
                {"index": 0, "total": 1}, self.root, None, None, [], 25, False, self.runner)
        self.assertEqual(result["status"], "passed")
        (home,) = homes
        self.assertFalse(home.exists())
        nss = f"sql:{home / '.pki/nssdb'}"
        self.assertEqual([call.args for call in tool.call_args_list], [
            ("mkcert", "-CAROOT"),
            ("certutil", "-N", "-d", nss, "--empty-password"),
            ("certutil", "-A", "-d", nss, "-n", "Sandbox local CA", "-t", "C,,", "-a", "-i",
             str(home / "rootCA.pem")),
        ])

    def test_other_https_origins_do_not_receive_the_sandbox_ca(self):
        canonical = {"domain": "fixture.tst", "url": "https://fixture.tst", "server": "nginx"}
        for caddy, entry in ((False, canonical), (True, dict(canonical, server="herd")),
                             (True, dict(canonical, url="https://elsewhere.test"))):
            with self.subTest(caddy=caddy, entry=entry):
                managed = e2e_toolchain.ManagedPlaywright(self.root, self.scratch, self.job_id, 25,
                                                         sandbox_caddy=caddy)
                with patch.object(managed, "_certificate_tool") as tool, \
                     patch.object(e2e_toolchain, "exec_docker") as docker:
                    managed.run(["npx", "playwright", "test"], {"SANDBOX_E2E_BASE_URL": entry["url"]},
                                instance=entry)
                tool.assert_not_called()
                self.assertFalse(any(arg.startswith("NODE_EXTRA_CA_CERTS=") for arg in docker.call_args.args))

    def test_symlinked_ca_is_refused_before_the_shard_launches(self):
        ca_root = self.root / "ca"
        ca_root.mkdir()
        unrelated = self.root / "unrelated"
        unrelated.write_bytes(self.public_ca)
        (ca_root / "rootCA.pem").symlink_to(unrelated)
        url = "https://fixture.tst"
        with patch.object(self.runner, "_certificate_tool", return_value=str(ca_root)) as tool, \
             patch.object(e2e_toolchain, "exec_docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "mkcert's public rootCA.pem and NSS certutil"):
                self.runner.run(["npx", "playwright", "test"], {"SANDBOX_E2E_BASE_URL": url},
                                instance={"domain": "fixture.tst"})
        tool.assert_called_once_with("mkcert", "-CAROOT")
        docker.assert_not_called()

    @patch("sandbox.e2e_toolchain.exec_docker")
    def test_missing_lock_refuses_before_docker_and_pnpm_failure_is_reported(self, docker):
        self.assertEqual(self.runner.prepare()["code"], "playwright_lockfile_missing")
        docker.assert_not_called()
        (self.root / "pnpm-lock.yaml").touch()
        docker.return_value = SimpleNamespace(returncode=1, termination_reason=None,
                                              stdout="", stderr="browser setup failed")
        problem = self.runner.prepare()
        self.assertEqual(problem["code"], "playwright_runner_setup_failed")
        self.assertEqual(problem["detail"], "browser setup failed")
        self.assertEqual(docker.call_args.args[-4:], ("corepack", "pnpm", "install", "--frozen-lockfile"))


if __name__ == "__main__":
    unittest.main()
