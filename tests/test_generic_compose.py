import os
import contextlib
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.runtimes.base import RuntimeDependencies, OperationRequest
from sandbox.services.process import BoundedProcessRunner
from sandbox.services.process import ProcessResult
from sandbox.runtimes.compose import ComposeAdapter, _bounded_exec_output
from tests.subprocess_support import synthetic_environment


class _Process:
    def __init__(self):
        self.calls = []

    def run(self, argv, *, cwd=None, env=None, timeout=None, json_output=False):
        self.calls.append((tuple(argv), cwd, timeout))
        if "config" in argv:
            return ProcessResult(tuple(argv), 0, "web\n", "")
        if "ps" in argv:
            return ProcessResult(tuple(argv), 0, json.dumps({
                "Service": "web", "State": "running", "Health": "",
            }), "")
        return ProcessResult(tuple(argv), 0, "started\n", "")


class _Http:
    def __init__(self):
        self.urls = []

    def probe(self, url, *, timeout=5):
        self.urls.append((url, timeout))
        return True


class _Ports:
    def allocate(self, preferred=None):
        return preferred or 49152


class _Registry:
    def __init__(self, root, descriptor):
        self.root = str(root)
        self.descriptor = descriptor
        self.records = {}

    def load_project_config(self, root, label="default"):
        return self.descriptor

    def registry_all(self):
        return {f"{self.root}::{label}": value for label, value in self.records.items()}

    def registry_find_instance(self, instance):
        return next((value for value in self.records.values() if value.get("instance") == instance), None)

    def registry_get(self, root, label="default"):
        return self.records.get(label)

    def registry_put(self, root, label="default", **fields):
        self.records[label] = dict(fields)
        return self.records[label]

    def registry_remove(self, root, label="default"):
        self.records.pop(label, None)
        return True


class TestGenericComposeAdapter(unittest.TestCase):
    def setUp(self):
        # A host with network ranges (e.g. a remote under $SANDBOX_HOME) must not
        # reach these fixtures; tests that need ranges patch their own.
        _ranges = patch("sandbox.remote_network.runtime.default_runtime", return_value=None)
        _ranges.start()
        self.addCleanup(_ranges.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        artifacts = Path(temporary.name)

        def artifact_dir(_adapter, runtime_id):
            path = artifacts / runtime_id
            path.mkdir(parents=True, exist_ok=True)
            return path

        patcher = patch.object(ComposeAdapter, "_artifact_dir", artifact_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_adapter(self, root):
        descriptor = {
            "root": str(root), "kind": "compose", "compose_file": str(root / "compose.yaml"),
            "service": "web", "internal_port": 80, "health_path": "/healthz",
            "display_name": root.name, "label": "default", "framework": "laravel",
        }
        process, http, ports = _Process(), _Http(), _Ports()
        registry = _Registry(root, descriptor)
        deps = RuntimeDependencies(process=process, http=http, ports=ports, paths=object(), proxy=object(), registry=registry)
        return ComposeAdapter(deps, registry, timeout=2), process, http, registry

    def test_frameworks_share_one_compose_adapter_and_ensure_is_idempotent(self):
        with tempfile.TemporaryDirectory(suffix=".site") as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, http, registry = self.make_adapter(root)

            first = adapter.invoke(OperationRequest(str(root), "ensure"))
            second = adapter.invoke(OperationRequest(str(root), "status"))

            self.assertTrue(first.ok)
            self.assertEqual(first.project_kind, "compose")
            self.assertEqual(first.data["framework"], "laravel")
            self.assertEqual(second.data["instance"], first.data["instance"])
            self.assertEqual(first.data["http_port"], 49152)
            self.assertTrue(any("--file" in call[0] and "sandbox.override.yaml" in " ".join(call[0]) for call in process.calls))
            self.assertEqual(http.urls, [("http://127.0.0.1:49152/healthz", 2)] * 2)

    def test_a_start_that_downloads_images_gets_longer_than_the_command_limit(self):
        with tempfile.TemporaryDirectory(suffix=".site") as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _http, _registry = self.make_adapter(root)
            for operation in ("ensure", "apply"):
                process.calls.clear()
                self.assertTrue(adapter.invoke(OperationRequest(str(root), operation)).ok)
                limits = [timeout for argv, _cwd, timeout in process.calls if "up" in argv]
                self.assertEqual(limits, [900.0], operation)

    def test_a_download_that_runs_out_of_time_says_what_to_do(self):
        with tempfile.TemporaryDirectory(suffix=".site") as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _http, _registry = self.make_adapter(root)
            answer = process.run

            def run(argv, **kwargs):
                if "up" in argv:
                    return ProcessResult(tuple(argv), 124, "", "process timed out",
                                         termination_reason="timeout")
                return answer(argv, **kwargs)
            process.run = run
            with self.assertRaisesRegex(RuntimeError, "within 900 seconds; run it again"):
                adapter.invoke(OperationRequest(str(root), "ensure"))

    def test_development_ranges_wrap_ensure_and_destroy(self):
        class Ranges:
            def __init__(self):
                self.events = []

            @contextlib.contextmanager
            def lifecycle(self, instance, *, exclusive=False):
                self.events.append(("lock", instance, exclusive))
                yield
                self.events.append(("unlock", instance))

            def prepare(self, instance):
                self.events.append(("prepare", instance))

            def compose_args(self, instance):
                return ["-f", f"/ranges/{instance}.yml"]

            def release(self, instance):
                self.events.append(("release", instance))
                return 1

        from sandbox.remote_network.ranges import RangeError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, _ = self.make_adapter(root)
            ranges = Ranges()
            with patch("sandbox.remote_network.runtime.default_runtime", return_value=ranges):
                ensured = adapter.invoke(OperationRequest(str(root), "ensure"))
                instance = ensured.data["instance"]
                up = next(call[0] for call in process.calls if "up" in call[0])
                self.assertEqual(up[up.index("-f") + 1], f"/ranges/{instance}.yml")
                self.assertLess(up.index("-f"), up.index("up"))
                adapter.invoke(OperationRequest(str(root), "destroy"))
                # destroy holds the lock exclusively through its release.
                self.assertEqual(ranges.events, [
                    ("lock", instance, False), ("prepare", instance), ("unlock", instance),
                    ("lock", instance, True), ("release", instance), ("unlock", instance)])

                adapter, process, _, _ = self.make_adapter(root)
                base = process.run
                process.run = lambda argv, **kw: (
                    ProcessResult(tuple(argv), 1, "", "Error response from daemon: Pool overlaps "
                                  "with other one on this address space")
                    if "up" in argv else base(argv, **kw))
                with self.assertRaises(RangeError) as caught:
                    adapter.invoke(OperationRequest(str(root), "ensure"))
                self.assertEqual(caught.exception.code, "range_network_collision")

    def test_status_matches_observed_compose_rows_arrays_and_empty_stop(self):
        cases = [
            ("", True, "stopped"), ("[]", True, "stopped"),
            ("started\n", False, "error"), ('{"Service":"web"}', False, "error"),
            (json.dumps({"Service": "web", "State": "exited"}), True, "stopped"),
            (json.dumps([{ "Service": "web", "State": "running", "Health": ""}]), True, "ready"),
            (json.dumps({"Service": "web", "State": "running", "Health": "starting"}), True, "unhealthy"),
            ("\n".join([json.dumps({"Service": "web", "State": "running"})] * 2), False, "error"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            for raw, ok, status in cases:
                with self.subTest(raw=raw):
                    adapter, process, http, _ = self.make_adapter(root)
                    process.run = lambda argv, **kwargs: ProcessResult(tuple(argv), 0, raw, "")
                    result = adapter.invoke(OperationRequest(str(root), "status"))
                    self.assertEqual((result.ok, result.data["status"]), (ok, status))
                    self.assertEqual(len(http.urls), 1 if status == "ready" else 0)

            adapter, process, http, _ = self.make_adapter(root)
            process.run = lambda argv, **kwargs: ProcessResult(tuple(argv), 0, json.dumps({
                "Service": "web", "State": "running", "Health": "healthy"}), "")
            http.probe = lambda *args, **kwargs: False
            self.assertEqual(adapter.invoke(OperationRequest(str(root), "status")).data["status"], "unhealthy")

    def _repair_adapter(self, root, volumes, *, run_rc=0, config_rc=0):
        (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
        adapter, process, _, _ = self.make_adapter(root)
        self.assertTrue(adapter.invoke(OperationRequest(str(root), "ensure")).ok)
        calls = []

        def run(argv, *, cwd=None, env=None, timeout=None, json_output=False):
            calls.append((tuple(argv), timeout))
            if "--format" in argv and "config" in argv:
                return ProcessResult(tuple(argv), config_rc, json.dumps(
                    {"services": {"web": {"volumes": volumes}}}), "bad config" if config_rc else "")
            if "run" in argv:
                return ProcessResult(tuple(argv), run_rc, "", "chown: denied" if run_rc else "")
            return ProcessResult(tuple(argv), 0, "", "")

        process.run = run
        return adapter, calls

    def test_ownership_repair_remounts_only_workspace_sources_without_nested_volumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "data").mkdir()
            volumes = [
                {"type": "bind", "source": str(root), "target": "/work"},
                {"type": "bind", "source": str(root / "cache"), "target": "/cache"},
                {"type": "volume", "source": "nm", "target": "/work/node_modules"},
                {"type": "bind", "source": str(root.parent / "other"), "target": "/other"},
                {"type": "bind", "source": "/var/run/docker.sock", "target": "/work/docker.sock"},
            ]
            adapter, calls = self._repair_adapter(root, volumes)
            result = adapter.invoke(OperationRequest(str(root), "ownership_repair", arguments={
                "uid": 1001, "gid": 1002, "timeout": 120}))
            self.assertTrue(result.ok)
            # The nested cache bind is covered by the outer workspace source.
            self.assertEqual(result.data["targets"], [str(root)])
            argv, timeout = calls[-1]
            self.assertEqual(timeout, 120.0)
            run = list(argv[argv.index("run"):])
            self.assertEqual(run, [
                "run", "--rm", "--no-deps", "-T", "--user", "0:0",
                "--volume", f"{root}:/sandbox-ownership-repair/0",
                "--entrypoint", "find", "web", "/sandbox-ownership-repair/0",
                "(", "!", "-user", "1001", "-o", "!", "-group", "1002", ")",
                "-exec", "chown", "-h", "1001:1002", "{}", "+"])
            self.assertFalse(any("other" in item or "docker.sock" in item for item in run))

            adapter, calls = self._repair_adapter(root, [
                {"type": "bind", "source": str(root / "a"), "target": "/a"},
                {"type": "bind", "source": str(root / "b"), "target": "/b"}])
            result = adapter.invoke(OperationRequest(str(root), "ownership_repair"))
            self.assertEqual(result.data["targets"], [str(root / "a"), str(root / "b")])
            self.assertIn(f"{root / 'b'}:/sandbox-ownership-repair/1", calls[-1][0])

    def test_ownership_repair_prepares_ranges_before_run(self):
        from sandbox.remote_network.ranges import RangeError

        class Ranges:
            def __init__(self, refusal=None):
                self.events, self.refusal = [], refusal

            @contextlib.contextmanager
            def lifecycle(self, instance, *, exclusive=False):
                self.events.append(("lock", exclusive))
                try:
                    yield
                finally:
                    self.events.append(("unlock",))

            def prepare(self, instance):
                self.events.append(("prepare",))
                if self.refusal is not None:
                    raise self.refusal

            def compose_args(self, instance):
                return ["-f", f"/ranges/{instance}.yml"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            adapter, calls = self._repair_adapter(
                root, [{"type": "bind", "source": str(root), "target": "/work"}])
            ranges = Ranges()
            with patch("sandbox.remote_network.runtime.default_runtime", return_value=ranges):
                self.assertTrue(adapter.invoke(OperationRequest(str(root), "ownership_repair")).ok)
            self.assertEqual(ranges.events, [("lock", False), ("prepare",), ("unlock",)])
            run = next(argv for argv, _ in calls if "run" in argv)
            files = [run[i + 1] for i, item in enumerate(run) if item == "-f"]
            self.assertTrue(files and files[-1].startswith("/ranges/"))
            self.assertLess(run.index("-f"), run.index("run"))

            # Exhaustion refuses before the repair container (and its networks) exists.
            adapter, calls = self._repair_adapter(
                root, [{"type": "bind", "source": str(root), "target": "/work"}])
            ranges = Ranges(RangeError("docker_network_subnet_exhausted", "no free subnet"))
            with patch("sandbox.remote_network.runtime.default_runtime", return_value=ranges), \
                    self.assertRaises(RangeError):
                adapter.invoke(OperationRequest(str(root), "ownership_repair"))
            self.assertFalse(any("run" in argv for argv, _ in calls))
            self.assertEqual(ranges.events[-1], ("unlock",))

    def test_ownership_repair_without_workspace_bind_is_a_successful_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            adapter, calls = self._repair_adapter(root, [
                {"type": "bind", "source": "/srv/data", "target": "/data"}])
            result = adapter.invoke(OperationRequest(str(root), "ownership_repair"))
            self.assertTrue(result.ok)
            self.assertEqual(result.data["reason"]["code"], "no_workspace_bind_mount")
            self.assertFalse(any("run" in call[0] for call in calls))

    def test_ownership_repair_reports_config_and_run_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bind = [{"type": "bind", "source": str(root), "target": "/work"}]
            adapter, _ = self._repair_adapter(root, bind, config_rc=1)
            result = adapter.invoke(OperationRequest(str(root), "ownership_repair"))
            self.assertEqual((result.ok, result.data["reason"]["code"]),
                             (False, "compose_config_unavailable"))
            adapter, _ = self._repair_adapter(root, bind, run_rc=1)
            result = adapter.invoke(OperationRequest(str(root), "ownership_repair"))
            self.assertEqual((result.ok, result.data["reason"]["code"], result.data["exit_code"]),
                             (False, "ownership_repair_failed", 1))
            with self.assertRaisesRegex(ValueError, "timeout"):
                adapter.invoke(OperationRequest(str(root), "ownership_repair",
                                                arguments={"timeout": 0}))

    def test_ownership_repair_requires_a_provisioned_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, _, _, _ = self.make_adapter(root)
            with self.assertRaisesRegex(ValueError, "provisioned"):
                adapter.invoke(OperationRequest(str(root), "ownership_repair"))

    def test_exec_requires_argument_list_and_never_accepts_shell_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, _, _, _ = self.make_adapter(root)
            with self.assertRaisesRegex(ValueError, "argv list"):
                adapter.invoke(OperationRequest(str(root), "exec", arguments={"argv": "sh -c id"}))

    def test_exec_honors_a_finite_durable_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, _ = self.make_adapter(root)
            adapter.invoke(OperationRequest(str(root), "exec", arguments={
                "argv": ["pnpm", "test:fast"], "timeout": 1200,
            }))
            self.assertEqual(process.calls[-1][2], 1200.0)
            with self.assertRaisesRegex(ValueError, "execution timeout"):
                adapter.invoke(OperationRequest(str(root), "exec", arguments={
                    "argv": ["pnpm", "test:fast"], "timeout": 0,
                }))

    def test_exec_success_preserves_output_and_registry_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)
            stdout = "test-start\n" + "x" * 12000 + "\ntest-end\n"

            def succeed(argv, *, cwd=None, env=None, timeout=None):
                if "config" in argv:
                    return ProcessResult(tuple(argv), 0, "web\n", "")
                return ProcessResult(tuple(argv), 0, stdout, "separate-stderr")

            process.run = succeed
            result = adapter.invoke(OperationRequest(
                str(root), "exec", arguments={"argv": ["pnpm", "test:fast"]}))
            self.assertTrue(result.ok)
            self.assertEqual(result.data["output"], stdout)
            self.assertNotIn("separate-stderr", result.data["output"])
            # ba09289: exec is an observation and never writes the registry record.
            self.assertIsNone(registry.registry_get(str(root)))

    def test_exec_success_bounds_utf8_output_with_both_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, _ = self.make_adapter(root)

            def succeed(argv, *, cwd=None, env=None, timeout=None):
                if "config" in argv:
                    return ProcessResult(tuple(argv), 0, "web\n", "")
                return ProcessResult(tuple(argv), 0,
                                     "test-start\n" + "😀" * 300000 + "\ntest-end\n", "")

            process.run = succeed
            result = adapter.invoke(OperationRequest(
                str(root), "exec", arguments={"argv": ["pnpm", "test:fast"]}))
            self.assertTrue(result.ok)
            output = result.data["output"]
            self.assertLessEqual(len(output.encode("utf-8")), 1_048_576)
            self.assertTrue(output.startswith("test-start\n"))
            self.assertTrue(output.endswith("\ntest-end\n"))
            self.assertIn("output truncated", output)

    def test_exec_failure_returns_separate_bounded_compose_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)

            def fail(argv, *, cwd=None, env=None, timeout=None):
                if "config" in argv:
                    return ProcessResult(tuple(argv), 0, "web\n", "")
                return ProcessResult(tuple(argv), 23,
                                     "stdout: beginning\n" + "x" * 5000 + "\nstdout: ending\n",
                                     "stderr: beginning\n" + "y" * 5000 + "\nstderr: ending\n")

            process.run = fail
            result = adapter.invoke(OperationRequest(
                str(root), "exec", arguments={"argv": ["pnpm", "test:fast"]}))
            self.assertFalse(result.ok)
            self.assertEqual(result.data["exit_code"], 23)
            self.assertEqual(result.data["stdout"],
                             "stdout: beginning\n" + "x" * 5000 + "\nstdout: ending\n")
            self.assertEqual(result.data["stderr"],
                             "stderr: beginning\n" + "y" * 5000 + "\nstderr: ending\n")
            self.assertNotIn("stderr: beginning", result.data["stdout"])
            self.assertNotIn("stdout: beginning", result.data["stderr"])
            self.assertIsNone(registry.registry_get(str(root)))

    def test_start_missing_network_returns_typed_failure_without_registry_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)
            registry.registry_put(
                str(root), instance="demo", label="default", service="web",
                http_port=49152,
            )
            before = dict(registry.records)

            def fail(argv, *, cwd=None, env=None, timeout=None):
                return ProcessResult(
                    tuple(argv), 1, "",
                    "Error response from daemon: network sandbox-demo_default not found",
                )

            process.run = fail
            result = adapter.invoke(OperationRequest(str(root), "start"))

            self.assertFalse(result.ok)
            self.assertEqual(result.data["error"]["code"], "stale_container_network")
            self.assertFalse(result.data["mutated"])
            self.assertEqual(
                result.data["recovery"]["command"],
                "./sb down --instance demo && ./sb up --instance demo",
            )
            self.assertEqual(registry.records, before)

    def test_exec_failure_bounds_custom_stream_and_retains_both_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)

            def fail(argv, *, cwd=None, env=None, timeout=None):
                if "config" in argv:
                    return ProcessResult(tuple(argv), 0, "web\n", "")
                return ProcessResult(tuple(argv), 17,
                                     "stdout-head\n" + "s" * 1_100_000 + "\nstdout-tail\n",
                                     "stderr-head\n" + "e" * 1_100_000 + "\nstderr-tail\n")

            process.run = fail
            result = adapter.invoke(OperationRequest(
                str(root), "exec", arguments={"argv": ["pnpm", "test:fast"]}))
            for stream, head, tail in (
                    ("stdout", "stdout-head\n", "\nstdout-tail\n"),
                    ("stderr", "stderr-head\n", "\nstderr-tail\n")):
                value = result.data[stream]
                self.assertLessEqual(len(value), 1_048_576)
                self.assertTrue(value.startswith(head))
                self.assertTrue(value.endswith(tail))
                self.assertIn("output truncated", value)
            self.assertEqual(result.data["exit_code"], 17)
            self.assertIsNone(registry.registry_get(str(root)))

    def test_exec_failure_with_real_runner_retains_edges_redacts_and_separates_streams(self):
        secret = "compose-failure-secret-sentinel"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            docker = root / "docker"
            docker.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "if 'config' in sys.argv:\n"
                "    print('web')\n"
                "    raise SystemExit(0)\n"
                f"sys.stdout.write('stdout-head\\n' + 's' * 1100000 + '\\nstdout-tail {secret}\\n')\n"
                f"sys.stderr.write('stderr-head\\n' + 'e' * 1100000 + '\\nstderr-tail {secret}\\n')\n"
                "raise SystemExit(23)\n"
            )
            docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
            descriptor = {
                "root": str(root), "kind": "compose", "compose_file": str(root / "compose.yaml"),
                "service": "web", "internal_port": 80, "health_path": "/healthz",
                "display_name": root.name, "label": "default", "framework": "node",
            }
            registry = _Registry(root, descriptor)
            class SyntheticRunner(BoundedProcessRunner):
                def run(self, argv, **kwargs):
                    kwargs["env"] = synthetic_environment({"PATH": f"{root}{os.pathsep}{os.defpath}"})
                    return super().run(argv, **kwargs)

            deps = RuntimeDependencies(
                process=SyntheticRunner(secret_values=(secret,)), http=_Http(), ports=_Ports(),
                paths=object(), proxy=object(), registry=registry,
            )
            adapter = ComposeAdapter(deps, registry)
            result = adapter.invoke(OperationRequest(
                str(root), "exec", arguments={"argv": ["pnpm", "test:fast"]}))
            self.assertFalse(result.ok)
            self.assertEqual(result.data["exit_code"], 23)
            for stream, head, tail in (
                    ("stdout", "stdout-head\n", "\nstdout-tail [REDACTED]\n"),
                    ("stderr", "stderr-head\n", "\nstderr-tail [REDACTED]\n")):
                value = result.data[stream]
                self.assertLessEqual(len(value.encode()), 1_048_576)
                self.assertTrue(value.startswith(head))
                self.assertTrue(value.endswith(tail))
                self.assertIn("output truncated", value)
                self.assertNotIn(secret, value)
            self.assertNotIn("stderr-head", result.data["stdout"])
            self.assertNotIn("stdout-head", result.data["stderr"])
            self.assertIsNone(registry.registry_get(str(root)))

    def test_compose_output_bound_is_utf8_safe_for_split_multibyte_edges(self):
        value = _bounded_exec_output(
            "compose-head-" + "😀" * 262_200 + "-compose-tail"
        )
        self.assertLessEqual(len(value.encode("utf-8")), 1_048_576)
        self.assertTrue(value.startswith("compose-head-"))
        self.assertTrue(value.endswith("-compose-tail"))
        self.assertIn("output truncated", value)

    def test_overlay_enforces_instance_resource_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, _ = self.make_adapter(root)
            adapter.invoke(OperationRequest(str(root), "ensure"))
            overlay = next(Path(part) for call, _, _ in process.calls for part in call
                           if part.endswith("sandbox.override.yaml"))
            content = overlay.read_text()
            self.assertIn('cpus: "2"', content)
            self.assertIn('mem_limit: "4096m"', content)
            self.assertIn("pids_limit: 512", content)

    def test_suspend_and_resume_use_stop_start_without_recreate_or_destroy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)
            registry.descriptor["instanceLifecycle"] = {"mode": "idle_stop"}
            adapter.invoke(OperationRequest(str(root), "ensure"))
            process.calls.clear()
            suspended = adapter.invoke(OperationRequest(str(root), "suspend"))
            resumed = adapter.invoke(OperationRequest(str(root), "resume"))
            self.assertTrue(suspended.ok)
            self.assertEqual(suspended.data["lifecycleState"], "asleep")
            self.assertTrue(resumed.ok)
            self.assertEqual(resumed.data["lifecycleState"], "ready")
            calls = [call[0] for call in process.calls]
            self.assertTrue(any("stop" in call for call in calls))
            self.assertTrue(any("start" in call for call in calls))
            self.assertFalse(any("down" in call for call in calls))
            self.assertIsNotNone(registry.registry_get(str(root)))

    def test_suspend_uses_default_idle_stop_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, _, _, _ = self.make_adapter(root)
            adapter.invoke(OperationRequest(str(root), "ensure"))
            result = adapter.invoke(OperationRequest(str(root), "suspend"))
            self.assertTrue(result.ok)
            self.assertEqual(result.data["lifecycleState"], "asleep")

    def test_suspend_respects_explicit_always_on_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, _, _, registry = self.make_adapter(root)
            registry.descriptor["instanceLifecycle"] = {"mode": "always_on"}
            adapter.invoke(OperationRequest(str(root), "ensure"))
            with self.assertRaisesRegex(ValueError, "idle_stop"):
                adapter.invoke(OperationRequest(str(root), "suspend"))

    def test_lifecycle_requires_a_provisioned_registry_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, _, _, _ = self.make_adapter(root)
            with self.assertRaisesRegex(ValueError, "provisioned instance"):
                adapter.invoke(OperationRequest(str(root), "resume"))

    def test_failed_status_is_never_reported_as_asleep(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)
            registry.descriptor["instanceLifecycle"] = {"mode": "idle_stop"}
            adapter.invoke(OperationRequest(str(root), "ensure"))

            def fail(argv, *, cwd=None, env=None, timeout=None):
                return ProcessResult(tuple(argv), 1, "", "Docker unavailable")

            process.run = fail
            status = adapter.invoke(OperationRequest(str(root), "status"))
            self.assertFalse(status.ok)
            self.assertEqual(status.data["status"], "error")
            self.assertEqual(status.data["lifecycleState"], "error")

    def test_ensure_can_recreate_a_dependency_bootstrapping_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, _, registry = self.make_adapter(root)
            registry.descriptor.update({"startup_timeout_seconds": 300, "recreate_on_ensure": True})
            adapter.invoke(OperationRequest(str(root), "ensure"))
            up_call = next(call for call, _, _ in process.calls if "up" in call)
            self.assertIn("--force-recreate", up_call)

    def test_health_timeout_includes_bounded_service_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, process, http, _ = self.make_adapter(root)
            adapter.timeout = 0.01
            http.probe = lambda *_args, **_kwargs: False

            def process_with_logs(argv, *, cwd=None, env=None, timeout=None):
                process.calls.append((tuple(argv), cwd, timeout))
                if "config" in argv:
                    return ProcessResult(tuple(argv), 0, "web\n", "")
                if "logs" in argv:
                    return ProcessResult(tuple(argv), 0, "pnpm install failed\n", "")
                return ProcessResult(tuple(argv), 0, "started\n", "")

            process.run = process_with_logs
            with self.assertRaisesRegex(RuntimeError, "(?s)health check.*pnpm install failed"):
                adapter.invoke(OperationRequest(str(root), "ensure"))
            self.assertTrue(any("logs" in call for call, _, _ in process.calls))

    def test_generic_health_timeout_reports_multiline_ps_array(self):
        rows = [{"Service": "db", "State": "running"}, {"Service": "web", "State": "exited", "ExitCode": 3}]
        for name, listing in (("array", json.dumps(rows, indent=2)),
                              ("object", json.dumps(rows[1], indent=2)),
                              ("lines", "\n".join(map(json.dumps, rows)))):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
                adapter, process, http, _ = self.make_adapter(root)
                adapter.timeout = 0.01
                http.probe = lambda *_args, **_kwargs: False

                def run(argv, *, cwd=None, env=None, timeout=None):
                    printed = "web\n" if "config" in argv else listing if "ps" in argv else ""
                    return ProcessResult(tuple(argv), 0, printed, "")

                process.run = run
                with self.assertRaisesRegex(RuntimeError, r"web is exited \(exit code 3\)"):
                    adapter.invoke(OperationRequest(str(root), "ensure"))

    def test_silent_health_timeout_names_the_state_and_keeps_the_instance(self):
        for logs_code, expected in ((0, "printed nothing to its log"),
                                    (1, "log failed with exit code 1")):
            with self.subTest(logs_code=logs_code), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
                adapter, process, http, _ = self.make_adapter(root)
                adapter.timeout = 0.01
                http.probe = lambda *_args, **_kwargs: False

                def silent(argv, *, cwd=None, env=None, timeout=None):
                    if "config" in argv:
                        return ProcessResult(tuple(argv), 0, "web\n", "")
                    if "logs" in argv:
                        return ProcessResult(tuple(argv), logs_code, "", "")
                    if "ps" in argv:
                        return ProcessResult(tuple(argv), 0, json.dumps(
                            {"Service": "web", "State": "exited", "ExitCode": 3}), "")
                    return ProcessResult(tuple(argv), 0, "", "")

                process.run = silent
                with self.assertRaisesRegex(
                        RuntimeError, r"web is exited \(exit code 3\).*sb logs --instance .*"
                        + expected):
                    adapter.invoke(OperationRequest(str(root), "ensure"))
                record = adapter.registry.registry_get(str(root), label="default")
                self.assertEqual(record["status"], "pending")

    def test_failed_generic_reensure_records_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            adapter, _process, http, registry = self.make_adapter(root)
            adapter.invoke(OperationRequest(str(root), "ensure"))
            registry.records["default"]["domain"] = "demo.example.test"
            before = dict(registry.records["default"])
            self.assertEqual(before["status"], "ready")
            adapter.timeout = 0.01
            http.probe = lambda *_args, **_kwargs: False
            with self.assertRaisesRegex(RuntimeError, "health check"):
                adapter.invoke(OperationRequest(str(root), "ensure"))
            self.assertEqual(registry.records["default"], {**before, "status": "pending"})

    def test_descriptor_validation_rejects_command_ambiguous_fields(self):
        invalid = (
            {"service": "web\nbad"},
            {"internal_port": True},
            {"health_path": "healthz"},
            {"health_path": "/health\x00z"},
            {"http_port": 70000},
        )
        for changes in invalid:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
                adapter, _, _, registry = self.make_adapter(root)
                registry.descriptor.update(changes)
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    adapter.invoke(OperationRequest(str(root), "status"))

    def test_constructor_rejects_unbounded_or_non_positive_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for timeout in (0, -1, float("nan"), True):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    ComposeAdapter(self.make_adapter(root)[0].dependencies, object(), timeout=timeout)


if __name__ == "__main__":
    unittest.main()
