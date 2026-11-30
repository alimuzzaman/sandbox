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
            from sandbox.application.context import _EXEC_WRAPPER
            args, kwargs = compose.call_args
            self.assertEqual(args[:6], ("exec", "-T", "wp", "sh", "-c", _EXEC_WRAPPER))
            self.assertEqual(args[6], "sandbox-exec")
            self.assertRegex(args[7], r"^/tmp/sandbox-exec-[0-9a-f]{24}\.pid$")
            self.assertEqual(args[8:], ("php", "-r", "echo 'argv with spaces';"))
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


# Stands in for the docker CLI: runs the argv after `exec -T <service>` in a
# new session, the way a container process outlives a killed docker client.
_FAKE_DOCKER = r'''
import subprocess, sys
argv = sys.argv[1:]
rest = argv[argv.index("exec") + 1:]
assert rest[0] == "-T", rest
child = subprocess.Popen(rest[2:], start_new_session=True)
code = child.wait()
sys.exit(code if code >= 0 else 128 - code)
'''


def _marked_processes(marker: str) -> list[int]:
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if marker.encode() in (entry / "cmdline").read_bytes():
                found.append(int(entry.name))
        except OSError:
            continue
    return found


class WordPressExecContainerTests(unittest.TestCase):
    """Run the real wrapper and stop programs; only the docker client is replaced."""

    def _exec(self, argv, timeout: int, **arguments):
        import sandbox_core as sc
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "docker.py"
            fake.write_text(_FAKE_DOCKER)
            with mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
                    mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
                    mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
                    mock.patch("sandbox.core._is_herd_instance", return_value=False), \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch.object(docker.shutil, "which", return_value="/usr/bin/docker"), \
                    mock.patch.object(docker, "_compose_base", return_value=[sys.executable, str(fake)]), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                return runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": list(argv), "timeout": timeout, **arguments}))

    def test_oversized_streams_are_bounded_while_read(self):
        result = self._exec([sys.executable, "-c",
            "import sys\n"
            "chunk = 'o' * 65536\n"
            "for _ in range(48): sys.stdout.write(chunk)\n"
            "for _ in range(48): sys.stderr.write(chunk.replace('o', 'e'))\n"], timeout=60)
        self.assertEqual(result.data["exit_code"], 0)
        for stream in ("stdout", "stderr"):
            self.assertLessEqual(len(result.data[stream].encode()), 1_048_576 + 64)
            self.assertTrue(result.data.get(f"{stream}_truncated"), stream)

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "needs Linux /proc")
    def test_timeout_keeps_partial_output_and_stops_the_container_tree(self):
        marker = f"317{os.getpid() % 1000:03d}"
        self.addCleanup(lambda: [os.kill(pid, 9) for pid in _marked_processes(marker)])
        result = self._exec(["sh", "-c", f"echo out-before; echo err-before >&2; "
                             f"sleep {marker}1 & sleep {marker}2; wait"], timeout=2)
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 124)
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertIn("out-before", result.data["stdout"])
        self.assertIn("err-before", result.data["stderr"])
        self.assertIs(result.data["in_container_stopped"], True)
        self.assertEqual(_marked_processes(marker), [])

    def test_stream_forwards_output_as_it_arrives(self):
        out = SimpleNamespace(buffer=io.BytesIO())
        err = SimpleNamespace(buffer=io.BytesIO())
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            result = self._exec(["sh", "-c", "echo streamed-out; echo streamed-err >&2; exit 23"],
                                timeout=30, stream=True)
        self.assertEqual(result.data["exit_code"], 23)
        self.assertTrue(result.data["streamed"])
        self.assertEqual(out.buffer.getvalue(), b"streamed-out\n")
        self.assertEqual(err.buffer.getvalue(), b"streamed-err\n")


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

    def test_attached_exec_refuses_a_label_the_instance_does_not_carry(self):
        with self.assertRaises(SystemExit) as raised:
            runtime.cmd_exec({}, _args(project_dir=None, instance="a-qa",
                                       resolved_instance="a-qa", label="prod"))
        self.assertEqual(raised.exception.code, 2)
        self.service.invoke.assert_not_called()

    def test_managed_native_durable_exec_honours_environment_selectors(self):
        for variable, value in (("SANDBOX_INSTANCE", "b-qa"), ("SANDBOX_LABEL", "qa")):
            with self.subTest(variable=variable), \
                    mock.patch("sandbox.application.context.managed_native_project_selected",
                               return_value=True), \
                    mock.patch.dict(os.environ, {variable: value}), \
                    self.assertRaises(SystemExit) as raised:
                runtime.cmd_exec({}, _args(local=True, detach=True))
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.submissions, [])

    def test_in_instance_fits_the_durable_deadline_and_streams(self):
        import time
        with mock.patch.dict(os.environ, {"SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 100)}):
            runtime.cmd_exec({}, _args(in_instance=True, local=True, json=False, timeout=100,
                                       resolved_instance="a-qa", label="qa"))
        arguments = self.service.invoke.call_args.args[0].arguments
        self.assertTrue(85 <= arguments["timeout"] <= 90, arguments["timeout"])
        self.assertIs(arguments["stream"], True)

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


class RuntimeDecisionTests(unittest.TestCase):
    """The job service must not pair one runtime with the other runtime's argv."""

    def test_runtime_change_after_admission_is_refused_before_launch(self):
        import time
        from sandbox.application.job_service import JobService
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage
        config = {"managed": True}

        def selected(_root, label="default"):
            return config["managed"]

        class FlippingService(JobService):
            def submit(self, submission, **kwargs):
                # The project switches to Compose after exec chose its argv.
                config["managed"] = False
                return super().submit(submission, **kwargs)

        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "ran-on-host"
            repository = JobRepository(Path(temp) / "registry.sqlite")
            self.addCleanup(repository.close)
            service = FlippingService(repository, JobStorage(temp, free_disk_reserve=0),
                                      components=None, runtime_selector=selected)
            dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: _target(temp)),
                            "job_service": service}
            errors = io.StringIO()
            refused = False
            with mock.patch("sandbox.application.context.durable_job_dependencies",
                            return_value=dependencies), \
                    mock.patch("sandbox.application.context.managed_native_project_selected",
                               side_effect=selected), \
                    mock.patch("sandbox.config.descriptors.primary_config",
                               return_value=Path(temp) / "sandbox.config.json"), \
                    mock.patch.dict(os.environ), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", errors):
                os.environ.pop("SANDBOX_INSTANCE", None)
                os.environ.pop("SANDBOX_LABEL", None)
                try:
                    runtime.cmd_exec({}, _args(project_dir=temp, local=True, detach=True,
                                               command=["--", "touch", str(marker)]))
                except SystemExit:
                    refused = True
            for _ in range(30):
                if marker.exists():
                    break
                time.sleep(.1)
            self.assertFalse(marker.exists(), "the guest argv ran on the host")
            self.assertTrue(refused)
            self.assertIn("execution_runtime_changed", errors.getvalue())


class DurableDeadlineTests(unittest.TestCase):
    def test_supervisor_exports_the_child_deadline(self):
        import time
        from sandbox.application.job_service import JobService
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage
        with tempfile.TemporaryDirectory() as temp:
            repository = JobRepository(Path(temp) / "registry.sqlite")
            self.addCleanup(repository.close)
            service = JobService(repository, JobStorage(temp, free_disk_reserve=0), components=None)
            started = time.time()
            submitted = service.submit(JobSubmission("test", temp, "p", "local", "deadline",
                ("/bin/sh", "-c", 'printf %s "$SANDBOX_DURABLE_DEADLINE_AT"'), 40, SourceIdentity("source")))
            for _ in range(200):
                state = service.get(submitted["job_id"])
                if state["lifecycle"] in {"succeeded", "failed", "timed_out"}:
                    break
                time.sleep(.05)
            self.assertEqual(state["lifecycle"], "succeeded", state)
            exported = float(service.read_output(submitted["job_id"])["data"])
        self.assertTrue(started + 35 <= exported <= time.time() + 40, (started, exported))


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

    def _refused(self, root, expected):
        with self.assertRaises(SystemExit):
            self._exec(root)
        self.assertIn(expected, runtime._remote_descriptor_refusal(str(root)))

    def test_ignored_symlink_to_a_tracked_file_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            root = self._repo(directory)
            (root / "real.json").write_text(json.dumps({"kind": "wordpress"}))
            (root / ".gitignore").write_text("sandbox.config.json\n")
            self._git(root, "add", "real.json", ".gitignore")
            self._git(root, "commit", "-q", "-m", "real")
            (root / "sandbox.config.json").symlink_to("real.json")
            self._refused(root, "ignored by Git")

    def test_project_below_the_checkout_root_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            checkout = self._repo(directory)
            site = checkout / "site"
            site.mkdir()
            (site / "sandbox.config.json").write_text(json.dumps({"kind": "wordpress"}))
            self._git(checkout, "add", "site/sandbox.config.json")
            self._git(checkout, "commit", "-q", "-m", "site")
            self._refused(site, "inside the Git checkout")

    def test_directory_that_is_not_a_git_checkout_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            root = Path(directory) / "plain"
            root.mkdir()
            (root / "sandbox.config.json").write_text(json.dumps({"kind": "wordpress"}))
            self._refused(root, "not a Git checkout")

    def test_descriptor_in_an_uninitialised_submodule_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"SANDBOX_HOME": str(Path(directory) / "home")}):
            module = Path(directory) / "module"
            module.mkdir()
            self._git(module, "init", "-q")
            (module / "README").write_text("m\n")
            self._git(module, "add", "README")
            self._git(module, "commit", "-q", "-m", "module")
            root = self._repo(directory)
            self._git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                      str(module), ".config/sandbox")
            self._git(root, "commit", "-q", "-m", "submodule")
            self._git(root, "submodule", "deinit", "-q", "-f", ".config/sandbox")
            (root / ".config" / "sandbox" / "sandbox.config.json").write_text(
                json.dumps({"kind": "wordpress"}))
            self._refused(root, "not carried to the remote")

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
    def _run(self, *, as_json, state=None):
        from sandbox.jobs.models import OutputQuery
        state = state or {"lifecycle": "failed", "exit_code": 23}

        def read_output(_job_id, query=None):
            if query is None:
                return {"data": "out\nerr\n", "has_more": False, "cursor": "c"}
            self.assertIsInstance(query, OutputQuery)
            return {"data": {"stdout": "out\n", "stderr": "err\n"}[query.stream],
                    "has_more": False, "cursor": "c"}

        service = SimpleNamespace(submit=lambda _s: {"job_id": "c" * 32},
                                  get=lambda _id: state,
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

    def test_json_keeps_the_page_and_adds_streams(self):
        code, out, _err = self._run(as_json=True)
        self.assertEqual(code, 23)
        self.assertEqual(json.loads(out)["output"], {
            "data": "out\nerr\n", "cursor": "c", "has_more": False,
            "stdout": "out\n", "stderr": "err\n"})

    def test_deadline_expiry_exits_124_and_signals_exit_128_plus_n(self):
        for state, expected in (({"lifecycle": "timed_out", "exit_code": -15}, 124),
                                ({"lifecycle": "timed_out", "exit_code": 137}, 124),
                                ({"lifecycle": "failed", "exit_code": -9}, 137)):
            with self.subTest(state=state):
                code, _out, _err = self._run(as_json=False, state=state)
                self.assertEqual(code, expected)


if __name__ == "__main__":
    unittest.main()
