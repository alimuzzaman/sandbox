from pathlib import Path
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import sandbox.commands.runtime as runtime
from sandbox.application.context import runtime_service
from sandbox.runtimes.base import OperationRequest, OperationResult


WORDPRESS = {"kind": "wordpress", "root": "/project",
             "wordpressRuntime": {"mode": "compose", "adapter": "compose"}}


class WordPressExecTests(unittest.TestCase):
    def test_exec_dispatches_argv_to_wp_and_preserves_child_result(self):
        import sandbox_core as sc
        for code in (0, 23):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
                    mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
                    mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
                    mock.patch("sandbox.core._is_herd_instance", return_value=False), \
                    mock.patch("sandbox.core.compose", return_value=SimpleNamespace(
                        returncode=code, stdout="child stdout\n", stderr="child stderr\n")) as compose:
                service = runtime_service({})
                self.assertIsNone(service.check("/project", "compose.exec"))
                result = service.invoke(OperationRequest("/project", "exec", arguments={
                    "argv": ["php", "-r", "echo 'argv with spaces';"], "timeout": 45}))
            self.assertEqual(result.ok, code == 0)
            self.assertEqual(result.project_kind, "wordpress")
            self.assertEqual(result.data["exit_code"], code)
            self.assertEqual(result.data["stdout"], "child stdout\n")
            self.assertEqual(result.data["stderr"], "child stderr\n")
            args, kwargs = compose.call_args
            self.assertEqual(args, ("exec", "-T", "wp", "php", "-r", "echo 'argv with spaces';"))
            self.assertEqual((kwargs["instance"], kwargs["check"], kwargs["timeout"]),
                             ("wp-unit", False, 45))

    def test_exec_without_registered_instance_never_calls_compose(self):
        import sandbox_core as sc
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
                mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
                mock.patch.object(sc, "registry_get", return_value=None), \
                mock.patch("sandbox.core.compose") as compose:
            result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={"argv": ["true"]}))
        self.assertFalse(result.ok)
        compose.assert_not_called()


class WordPressExecStreamTests(unittest.TestCase):
    """Run a real child through compose() with only the Docker binary replaced."""

    def _exec(self, script: str, timeout: int):
        import sandbox_core as sc
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
                mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
                mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
                mock.patch("sandbox.core._is_herd_instance", return_value=False), \
                mock.patch.object(docker, "_require_local_docker_runtime"), \
                mock.patch.object(docker.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(docker, "_compose_base", return_value=[sys.executable, "-c", script]), \
                mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
            return runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                "argv": ["php", "-v"], "timeout": timeout}))

    def test_oversized_streams_are_bounded_while_read(self):
        result = self._exec(
            "import sys\n"
            "chunk = 'o' * 65536\n"
            "for _ in range(48): sys.stdout.write(chunk)\n"
            "for _ in range(48): sys.stderr.write(chunk.replace('o', 'e'))\n", timeout=60)
        self.assertEqual(result.data["exit_code"], 0)
        for stream in ("stdout", "stderr"):
            self.assertLessEqual(len(result.data[stream].encode()), 1_048_576 + 64)
            self.assertTrue(result.data.get(f"{stream}_truncated"), stream)

    def test_timeout_returns_a_result_with_partial_output(self):
        result = self._exec(
            "import sys, time\n"
            "sys.stdout.write('out-before\\n'); sys.stdout.flush()\n"
            "sys.stderr.write('err-before\\n'); sys.stderr.flush()\n"
            "time.sleep(30)\n", timeout=2)
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 124)
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertIn("out-before", result.data["stdout"])
        self.assertIn("err-before", result.data["stderr"])


def _args(**overrides):
    values = {"project_dir": "/projects/a", "command": ["--", "npm", "test"],
              "repair_workspace_ownership": False, "request_id": None, "in_instance": False,
              "local": False, "remote": None, "workspace": None, "detach": False, "json": True,
              "output_profile": "smart", "timeout": None, "resolved_instance": None,
              "instance": None, "label": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def _target(root, kind="local", remote=None):
    return SimpleNamespace(kind=kind, project_root=str(root), remote_name=remote,
                           sources={"identity": f"project:{root}"}, workspace_label="default",
                           runtime_policy={})


class ExecInstanceOwnershipTests(unittest.TestCase):
    """Two projects that both own a `qa` instance."""

    REGISTRY = {
        "a-qa": {"instance": "a-qa", "root": "/projects/a", "label": "qa"},
        "b-qa": {"instance": "b-qa", "root": "/projects/b", "label": "qa"},
    }

    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("SANDBOX_INSTANCE", None)
        os.environ.pop("SANDBOX_LABEL", None)
        registry = self.REGISTRY
        fake_core = SimpleNamespace(
            registry_find_instance=registry.get,
            resolve_registered_instance=lambda root, label=None: next((
                record for record in registry.values()
                if record["root"] == str(root) and label in (None, record["label"])), None),
            load_project_config=lambda _root, label="default": {"kind": "wordpress"},
        )
        self.service = mock.Mock()
        self.service.invoke.return_value = OperationResult(True, "exec", "/projects/a", "wordpress",
                                                           {"exit_code": 0, "stdout": "", "stderr": ""})
        self.submissions = []
        self.dependencies = {
            "target_service": SimpleNamespace(resolve=lambda _request: _target("/projects/a")),
            "job_service": SimpleNamespace(submit=lambda s: self.submissions.append(s) or {"job_id": "a" * 32}),
        }
        for fixture in (
            mock.patch.object(runtime, "_core", return_value=fake_core),
            mock.patch.object(runtime, "runtime_service", return_value=self.service),
            mock.patch.object(runtime, "preflight_instance_capability", return_value=None),
            mock.patch("sandbox.application.context.durable_job_dependencies",
                       return_value=self.dependencies),
            mock.patch("sandbox.application.context.managed_native_project_selected", return_value=False),
            mock.patch("sandbox.config.descriptors.primary_config", return_value=Path("/projects/a/sandbox.config.json")),
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_in_instance_refuses_another_projects_instance_with_the_same_label(self):
        with self.assertRaises(SystemExit) as raised:
            runtime.cmd_exec({}, _args(in_instance=True, local=True, instance="b-qa",
                                       resolved_instance="b-qa", label="qa"))
        self.assertEqual(raised.exception.code, 2)
        self.service.invoke.assert_not_called()

    def test_attached_exec_refuses_project_dir_and_instance_of_two_projects(self):
        with self.assertRaises(SystemExit):
            runtime.cmd_exec({}, _args(instance="b-qa", resolved_instance="b-qa"))
        self.service.invoke.assert_not_called()

    def test_durable_local_refuses_conflicting_selectors_before_submission(self):
        with self.assertRaises(SystemExit) as raised:
            runtime.cmd_exec({}, _args(local=True, detach=True, instance="b-qa", label="qa"))
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.submissions, [])

    def test_durable_local_names_the_one_resolved_instance(self):
        runtime.cmd_exec({}, _args(local=True, detach=True, label="qa"))
        argv = self.submissions[0].argv
        self.assertEqual(argv[argv.index("--instance") + 1], "a-qa")
        self.assertEqual(argv[argv.index("--label") + 1], "qa")
        self.assertEqual(argv[argv.index("--project-dir") + 1], "/projects/a")
        self.assertEqual(argv[-3:], ("--", "npm", "test"))


class ManagedNativeDurableExecTests(unittest.TestCase):
    def test_guest_receives_the_original_argv(self):
        submissions = []
        dependencies = {
            "target_service": SimpleNamespace(resolve=lambda _request: _target("/projects/m")),
            "job_service": SimpleNamespace(submit=lambda s: submissions.append(s) or {"job_id": "m" * 32}),
        }
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.application.context.managed_native_project_selected", return_value=True), \
                mock.patch("sandbox.config.descriptors.primary_config",
                           return_value=Path("/projects/m/sandbox.config.json")), \
                mock.patch("sys.stdout", io.StringIO()):
            runtime.cmd_exec({}, _args(project_dir="/projects/m", local=True, detach=True))
        from sandbox.jobs import supervisor
        requests = []
        with mock.patch("sandbox.application.context.execute_project",
                        side_effect=lambda _cfg, request: requests.append(request) or SimpleNamespace(
                            ok=True, exit_code=0, state="succeeded", data={"stdout": "", "stderr": ""})):
            supervisor._run_managed_native({
                "job_id": "m" * 32, "argv": list(submissions[0].argv), "project_root": "/projects/m",
                "label": "default", "deadline_seconds": 60, "cwd": "/projects/m",
            }, mock.Mock(), mock.Mock())
        self.assertEqual(requests[0].argv, ("npm", "test"))


class RemoteDescriptorTransferTests(unittest.TestCase):
    """Remote exec admits only descriptors the exact-tree deploy will carry."""

    class Submitted(Exception):
        pass

    def _git(self, root, *argv):
        subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *argv],
                       cwd=root, check=True, capture_output=True, timeout=30)

    def _repo(self, directory):
        root = Path(directory) / "project"
        root.mkdir()
        self._git(root, "init", "-q")
        (root / "README").write_text("x\n")
        self._git(root, "add", "README")
        self._git(root, "commit", "-q", "-m", "init")
        return root

    def _exec(self, root):
        transport = mock.Mock()
        transport.return_value.submit.side_effect = self.Submitted
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda _request: _target(root, kind="remote", remote="vps"))}
        errors = io.StringIO()
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.transports.remote_jobs.RemoteJobTransport", transport), \
                mock.patch("sys.stderr", errors):
            runtime.cmd_exec({}, _args(project_dir=str(root), remote="vps", detach=True))
        return errors.getvalue()

    def test_tracked_nested_and_untracked_descriptors_are_submitted(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            root = self._repo(directory)
            nested = root / ".config" / "sandbox"
            nested.mkdir(parents=True)
            (nested / "sandbox.config.json").write_text(json.dumps({"kind": "wordpress"}))
            self._git(root, "add", ".config/sandbox/sandbox.config.json")
            self._git(root, "commit", "-q", "-m", "config")
            with self.assertRaises(self.Submitted):
                self._exec(root)
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            root = self._repo(directory)
            (root / "sandbox.config.json").write_text(json.dumps({"kind": "wordpress"}))
            with self.assertRaises(self.Submitted):
                self._exec(root)

    def test_ignored_descriptor_is_refused_before_transfer(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            root = self._repo(directory)
            (root / ".gitignore").write_text("sandbox.config.json\n")
            self._git(root, "add", ".gitignore")
            self._git(root, "commit", "-q", "-m", "ignore")
            (root / "sandbox.config.json").write_text(json.dumps({"kind": "wordpress"}))
            with self.assertRaises(SystemExit):
                self._exec(root)
            self.assertIn("ignored by Git", runtime._remote_descriptor_refusal(str(root)))

    def test_shared_home_descriptor_is_refused_before_transfer(self):
        from sandbox.config.descriptors import shared_config_home
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            root = self._repo(directory)
            shared = shared_config_home(root)
            shared.mkdir(parents=True)
            (shared / "sandbox.config.json").write_text(json.dumps({"kind": "wordpress"}))
            with self.assertRaises(SystemExit):
                self._exec(root)
            self.assertIn("shared config home", runtime._remote_descriptor_refusal(str(root)))


class AttachedLocalExecTests(unittest.TestCase):
    def _run(self, *, as_json):
        from sandbox.jobs.models import OutputQuery

        def read_output(_job_id, query=None):
            if query is None:
                return {"data": "out\nerr\n", "has_more": False, "cursor": "c"}
            self.assertIsInstance(query, OutputQuery)
            return {"data": {"stdout": "out\n", "stderr": "err\n"}[query.stream],
                    "has_more": False, "cursor": "c"}

        service = SimpleNamespace(submit=lambda _s: {"job_id": "c" * 32},
                                  get=lambda _id: {"lifecycle": "failed", "exit_code": 23},
                                  read_output=read_output)
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: _target("/projects/a")),
                        "job_service": service}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.application.context.managed_native_project_selected", return_value=False), \
                mock.patch("sandbox.config.descriptors.primary_config",
                           return_value=Path("/projects/a/sandbox.config.json")), \
                mock.patch.object(runtime, "_local_exec_owner", create=True, return_value={
                    "instance": "a-qa", "root": "/projects/a", "label": "qa"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as raised:
            runtime.cmd_exec({}, _args(local=True, json=as_json))
        return raised.exception.code, out.getvalue(), err.getvalue()

    def test_child_streams_and_exit_status_survive(self):
        code, out, err = self._run(as_json=False)
        self.assertEqual(code, 23)
        self.assertEqual(out, "out\n")
        self.assertIn("err\n", err)

    def test_json_keeps_streams_separate(self):
        code, out, _err = self._run(as_json=True)
        self.assertEqual(code, 23)
        self.assertEqual(json.loads(out)["output"], {"stdout": "out\n", "stderr": "err\n"})


if __name__ == "__main__":
    unittest.main()
