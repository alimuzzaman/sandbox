from pathlib import Path
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

import sandbox.commands.runtime as runtime
from sandbox.application.context import runtime_service
from sandbox.runtimes.base import OperationRequest, OperationResult


WORDPRESS = {"kind": "wordpress", "root": "/project",
             "wordpressRuntime": {"mode": "compose", "adapter": "compose"}}
REPO = Path(__file__).resolve().parents[1]


def _removed(name, **_kwargs):
    return {"container": name, "removed_verified": True, "rm_exit": 1, "detail": None}


@contextlib.contextmanager
def _wordpress_instance(directory, **extra):
    import sandbox_core as sc
    with mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
            mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
            mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
            mock.patch("sandbox.core._is_herd_instance", return_value=False):
        yield


class WordPressExecTests(unittest.TestCase):
    def test_exec_runs_argv_as_the_command_of_a_named_one_off_container(self):
        for code in (0, 23):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), \
                    mock.patch("sandbox.core.remove_exec_container", side_effect=_removed) as remove, \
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
            name = args[5]
            self.assertEqual(args[:5], ("run", "--rm", "--no-deps", "-T", "--name"))
            self.assertRegex(name, r"^sandbox-exec-[0-9a-f]{12}$")
            self.assertEqual(args[6:], ("--entrypoint", "php", "wp", "-r", "echo 'argv with spaces';"))
            self.assertEqual((kwargs["instance"], kwargs["check"], kwargs["timeout"]),
                             ("wp-unit", False, 45))
            remove.assert_called_once_with(name)
            self.assertTrue(result.data["container_removed"])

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

    def test_no_wrapper_or_process_walk_remains(self):
        import sandbox.application.context as context
        self.assertFalse(hasattr(context, "_EXEC_WRAPPER"))
        self.assertFalse(hasattr(context, "_EXEC_STOP"))
        source = Path(context.__file__).read_text()
        self.assertNotIn("/proc/", source.split("def wordpress_exec", 1)[1].split("def _wordpress_power", 1)[0])


# Stands in for the docker CLI: `compose ... run ... --entrypoint E wp ARGS`
# starts [E, *ARGS] in a new session, the way a container outlives a killed
# docker client.
_FAKE_DOCKER = r'''
import subprocess, sys
argv = sys.argv[1:]
rest = argv[argv.index("run") + 1:]
entrypoint = rest[rest.index("--entrypoint") + 1]
command = [entrypoint, *rest[rest.index("wp") + 1:]]
child = subprocess.Popen(command, start_new_session=True)
code = child.wait()
sys.exit(code if code >= 0 else 128 - code)
'''


class WordPressExecContainerTests(unittest.TestCase):
    """Run real children through compose(); the docker CLI and rm are stand-ins."""

    def _exec(self, argv, timeout, remove=_removed, **arguments):
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "docker.py"
            fake.write_text(_FAKE_DOCKER)
            with _wordpress_instance(directory), \
                    mock.patch("sandbox.core.remove_exec_container", side_effect=remove) as removal, \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch.object(docker.shutil, "which", return_value="/usr/bin/docker"), \
                    mock.patch.object(docker, "_compose_base", return_value=[sys.executable, str(fake)]), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": list(argv), "timeout": timeout, **arguments}))
        return result, removal

    def test_oversized_streams_are_bounded(self):
        result, _ = self._exec([sys.executable, "-c",
            "import sys\n"
            "chunk = 'o' * 65536\n"
            "for _ in range(48): sys.stdout.write(chunk)\n"
            "for _ in range(48): sys.stderr.write(chunk.replace('o', 'e'))\n"], timeout=60)
        self.assertEqual(result.data["exit_code"], 0)
        for stream in ("stdout", "stderr"):
            self.assertLessEqual(len(result.data[stream].encode()), 1_048_576 + 64)
            self.assertTrue(result.data.get(f"{stream}_truncated"), stream)

    def test_timeout_keeps_partial_output_and_removes_the_named_container(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            result, removal = self._exec(
                ["sh", "-c", "echo out-before; echo err-before >&2; exec sleep 30"],
                timeout=2, receipt=str(receipt), job_id="c" * 32)
            record = json.loads(receipt.read_text())
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 124)
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertIn("out-before", result.data["stdout"])
        self.assertIn("err-before", result.data["stderr"])
        self.assertIn("process timed out", result.data["stderr"])
        name = result.data["container"]
        self.assertRegex(name, r"^sandbox-exec-c{16}-[0-9a-f]{12}$")
        removal.assert_called_once_with(name)
        self.assertEqual(record, {"schema": 1, "container": name, "state": "removed",
                                  "removed_verified": True, "outcome": "deadline_exceeded",
                                  "exit_code": 124})

    def test_sigterm_removes_the_container_and_reports_cancelled(self):
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        self.addCleanup(timer.cancel)
        result, removal = self._exec(["sleep", "30"], timeout=30)
        self.assertEqual(result.data["reason"]["code"], "exec_cancelled")
        self.assertEqual(result.data["exit_code"], 130)
        removal.assert_called_once_with(result.data["container"])

    def test_unverified_removal_is_reported_not_ok(self):
        def failed(name, **_kwargs):
            return {"container": name, "removed_verified": False, "rm_exit": 1, "detail": "rm failed"}
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            result, _ = self._exec(["true"], timeout=30, remove=failed, receipt=str(receipt))
            record = json.loads(receipt.read_text())
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "exec_container_unverified")
        self.assertEqual((record["state"], record["removed_verified"]), ("unverified", False))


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


REGISTRY = {
    "a-qa": {"instance": "a-qa", "root": "/projects/a", "label": "qa"},
    "b-qa": {"instance": "b-qa", "root": "/projects/b", "label": "qa"},
}


def _fake_core():
    return SimpleNamespace(
        registry_find_instance=REGISTRY.get,
        resolve_registered_instance=lambda root, label=None: next((
            record for record in REGISTRY.values()
            if record["root"] == str(root) and label in (None, record["label"])), None),
        load_project_config=lambda _root, label="default": {"kind": "wordpress"},
    )


class ExecInstanceOwnershipTests(unittest.TestCase):
    """Two projects that both own a `qa` instance."""

    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for variable in ("SANDBOX_INSTANCE", "SANDBOX_LABEL", "SANDBOX_DURABLE_DEADLINE_AT",
                         "SANDBOX_DURABLE_EXEC_RECEIPT", "SANDBOX_DURABLE_JOB_ID"):
            os.environ.pop(variable, None)
        self.service = mock.Mock()
        self.service.invoke.return_value = OperationResult(True, "exec", "/projects/a", "wordpress",
                                                           {"exit_code": 0, "stdout": "", "stderr": ""})
        self.submissions = []
        self.dependencies = {
            "target_service": SimpleNamespace(resolve=lambda _request: _target("/projects/a")),
            "job_service": SimpleNamespace(submit=lambda s: self.submissions.append(s) or {"job_id": "a" * 32}),
        }
        for fixture in (
            mock.patch.object(runtime, "_core", return_value=_fake_core()),
            mock.patch.object(runtime, "runtime_service", return_value=self.service),
            mock.patch.object(runtime, "preflight_instance_capability", return_value=None),
            mock.patch("sandbox.application.context.durable_job_dependencies",
                       return_value=self.dependencies),
            mock.patch("sandbox.application.context.managed_native_project_selected", return_value=False),
            mock.patch("sandbox.config.descriptors.primary_config", return_value=Path("/projects/a/sandbox.config.json")),
            mock.patch("sandbox.config.descriptors.discover_project_kind", return_value="wordpress"),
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

    def test_bare_exec_in_project_a_refuses_an_environment_instance_of_project_b(self):
        os.environ["SANDBOX_INSTANCE"] = "b-qa"
        with self.assertRaises(SystemExit) as raised:
            runtime.cmd_exec({}, _args(project_dir=None, resolved_instance="b-qa"))
        self.assertEqual(raised.exception.code, 2)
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

    def test_in_instance_reserves_cleanup_time_and_passes_the_receipt(self):
        os.environ.update({"SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 100),
                           "SANDBOX_DURABLE_EXEC_RECEIPT": "/tmp/receipt.json",
                           "SANDBOX_DURABLE_JOB_ID": "d" * 32})
        runtime.cmd_exec({}, _args(in_instance=True, local=True, json=False, timeout=100,
                                   resolved_instance="a-qa", label="qa"))
        arguments = self.service.invoke.call_args.args[0].arguments
        self.assertTrue(75 <= arguments["timeout"] <= 80, arguments["timeout"])
        self.assertEqual((arguments["receipt"], arguments["job_id"]), ("/tmp/receipt.json", "d" * 32))
        self.assertNotIn("stream", arguments)

    def test_in_instance_without_time_for_cleanup_starts_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            os.environ.update({"SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 10),
                               "SANDBOX_DURABLE_EXEC_RECEIPT": str(receipt)})
            with self.assertRaises(SystemExit) as raised:
                runtime.cmd_exec({}, _args(in_instance=True, local=True, json=False,
                                           resolved_instance="a-qa", label="qa"))
            record = json.loads(receipt.read_text())
        self.assertEqual(raised.exception.code, 124)
        self.service.invoke.assert_not_called()
        self.assertEqual((record["outcome"], record["removed_verified"]), ("deadline_exceeded", True))

    def test_durable_local_names_the_one_resolved_instance(self):
        runtime.cmd_exec({}, _args(local=True, detach=True, label="qa"))
        submission = self.submissions[0]
        argv = submission.argv
        self.assertEqual(submission.kind, "wordpress-exec")
        self.assertEqual(argv[argv.index("--instance") + 1], "a-qa")
        self.assertEqual(argv[argv.index("--label") + 1], "qa")
        self.assertEqual(argv[argv.index("--project-dir") + 1], "/projects/a")
        self.assertEqual(argv[-3:], ("--", "npm", "test"))

    def test_compose_projects_keep_the_plain_exec_kind(self):
        with mock.patch("sandbox.config.descriptors.discover_project_kind", return_value="compose"):
            runtime.cmd_exec({}, _args(local=True, detach=True, label="qa"))
        self.assertEqual(self.submissions[0].kind, "exec")


class CliSelectorTests(unittest.TestCase):
    def test_sb_exec_in_project_a_with_sandbox_instance_of_b_is_refused(self):
        import sandbox.cli as cli
        import sandbox.commands.migrate as migrate
        service = mock.Mock()
        cli_core = SimpleNamespace(registry_all=lambda: {}, find_project_root=lambda path: Path(path),
                                   registry_list_for_root=lambda _root: [REGISTRY["a-qa"]])
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", ["sb", "exec", "--", "true"]), \
                mock.patch.dict(os.environ, {"SANDBOX_INSTANCE": "b-qa"}), \
                mock.patch.object(cli, "COMMANDS", {"exec": runtime.cmd_exec}), \
                mock.patch.object(cli, "load_config", return_value={}), \
                mock.patch.object(cli, "resolve_instances", return_value=dict(REGISTRY)), \
                mock.patch.object(cli, "_cwd_instance", return_value="a-qa"), \
                mock.patch.object(cli, "_core", return_value=cli_core), \
                mock.patch.object(cli, "preflight_instance_capability", return_value=None), \
                mock.patch.object(migrate, "maybe_auto_migrate"), \
                mock.patch.object(migrate, "finalize_auto_migration", return_value=False), \
                mock.patch.object(cli, "write_compose_files"), \
                mock.patch.object(cli, "write_env_for_compose"), \
                mock.patch("sandbox.controller_update.hook.maybe_auto_update"), \
                mock.patch.object(runtime, "_core", return_value=_fake_core()), \
                mock.patch.object(runtime, "runtime_service", return_value=service), \
                mock.patch.object(runtime, "preflight_instance_capability", return_value=None), \
                mock.patch("sandbox.application.context.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: _target("/projects/a"))}), \
                mock.patch("sys.stderr", errors), self.assertRaises(SystemExit) as raised:
            cli.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("exec_selector_conflict", errors.getvalue())
        service.invoke.assert_not_called()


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
        self.assertEqual(submissions[0].kind, "exec")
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


def _real_service(temp, *, scheduler=False):
    from sandbox.application.job_service import JobService
    from sandbox.jobs.registry import JobRepository
    from sandbox.jobs.scheduler import JobScheduler
    from sandbox.jobs.storage import JobStorage
    repository = JobRepository(Path(temp) / "registry.sqlite")
    service = JobService(repository, JobStorage(temp, free_disk_reserve=0), components=None,
                         scheduler=JobScheduler(repository, min_free_disk_mb=0, min_free_memory_mb=0)
                         if scheduler else None)
    return repository, service


def _submit_and_wait(service, temp, kind, argv, deadline, *, label="default", wait=60):
    from sandbox.jobs.models import JobSubmission, SourceIdentity
    submitted = service.submit(JobSubmission(kind, temp, "p", "local", label, tuple(argv),
                                             deadline, SourceIdentity("source")))
    end = time.monotonic() + wait
    while time.monotonic() < end:
        state = service.get(submitted["job_id"])
        fenced = (state.get("termination_reason") == "exec_container_cleanup_unverified"
                  and not _supervisor_alive(state))
        if fenced or state["lifecycle"] in {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}:
            return submitted["job_id"], state
        time.sleep(.1)
    raise AssertionError("job did not reach a terminal state")


def _supervisor_alive(state):
    pid = (state.get("process") or {}).get("supervisor_pid")
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A finished supervisor is a zombie until the service reaps it.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
    except (OSError, IndexError):
        return True


def _fences(repository, job_id):
    with repository.transaction() as connection:
        return connection.execute("SELECT COUNT(*) FROM job_events WHERE job_id=? "
                                  "AND kind='supervisor_stop_uncertain'", (job_id,)).fetchone()[0]


def _leases(repository, job_id):
    with repository.transaction() as connection:
        return connection.execute("SELECT COUNT(*) FROM workspace_leases WHERE job_id=?",
                                  (job_id,)).fetchone()[0]


class ExecHandoffSupervisorTests(unittest.TestCase):
    """The real supervisor, with a shell standing in for the exec child."""

    PRINT_ENV = 'printf "%s|%s" "${SANDBOX_DURABLE_DEADLINE_AT:-}" "${SANDBOX_DURABLE_EXEC_RECEIPT:-}"'

    def test_only_wordpress_exec_jobs_see_the_deadline_and_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            repository, service = _real_service(temp)
            self.addCleanup(repository.close)
            started = time.time()
            plain, _ = _submit_and_wait(service, temp, "exec", ("/bin/sh", "-c", self.PRINT_ENV), 40,
                                        label="plain")
            wordpress, state = _submit_and_wait(service, temp, "wordpress-exec",
                                                ("/bin/sh", "-c", self.PRINT_ENV), 40, label="wp")
            self.assertEqual(service.read_output(plain)["data"], "|")
            deadline, receipt = service.read_output(wordpress)["data"].split("|")
        self.assertTrue(started + 35 <= float(deadline) <= time.time() + 40, deadline)
        self.assertTrue(receipt.endswith("exec-container.json"), receipt)

    def _receipt_job(self, record, exit_code):
        script = (f"printf '%s' '{json.dumps({'schema': 1, **record})}' > "
                  f'"$SANDBOX_DURABLE_EXEC_RECEIPT"; exit {exit_code}')
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, service = _real_service(temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id, state = _submit_and_wait(service, temp, "wordpress-exec", ("/bin/sh", "-c", script), 40)
        return repository, job_id, state

    def test_a_deadline_stop_is_timed_out_but_an_argv_exit_124_is_failed(self):
        _, _, stopped = self._receipt_job({"container": "c", "state": "removed", "removed_verified": True,
                                           "outcome": "deadline_exceeded", "exit_code": 124}, 124)
        repository, job_id, own = self._receipt_job({"container": "c", "state": "removed",
                                                     "removed_verified": True, "outcome": "completed",
                                                     "exit_code": 124}, 124)
        self.assertEqual((stopped["lifecycle"], stopped["exit_code"]), ("timed_out", 124))
        self.assertEqual((own["lifecycle"], own["exit_code"]), ("failed", 124))
        self.assertEqual(_leases(repository, job_id), 0)

    def test_unverified_container_keeps_the_lease_behind_the_stop_fence(self):
        repository, job_id, state = self._receipt_job(
            {"container": "c", "state": "unverified", "removed_verified": False,
             "outcome": "deadline_exceeded", "exit_code": 124}, 124)
        self.assertEqual(state["lifecycle"], "cancelling")
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertEqual(_fences(repository, job_id), 1)
        self.assertEqual(_leases(repository, job_id), 1)
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)


# Runs inside a real durable job: the in-instance exec path against a
# throwaway Compose project on the real Docker engine.
_DRIVER = r'''
import json, os, sys
sys.path.insert(0, REPO)
from pathlib import Path
from unittest import mock
import sandbox_core as sc
from sandbox.runtimes.base import OperationRequest
import sandbox.core as core
import sandbox.core._docker as docker
import sandbox.commands.runtime as runtime
from sandbox.application.context import runtime_service
mode, project, compose_file, home = sys.argv[1:5]
real_remove = core.remove_exec_container
def failing_remove(name, **kwargs):
    return {"container": name, "removed_verified": False, "rm_exit": 1, "detail": "simulated rm -f failure"}
with mock.patch.object(sc, "sandbox_base", return_value=Path(home)), \
        mock.patch.object(sc, "load_project_config", return_value={"kind": "wordpress", "root": home,
            "wordpressRuntime": {"mode": "compose", "adapter": "compose"}}), \
        mock.patch.object(sc, "registry_get", return_value={"instance": "exec-test"}), \
        mock.patch("sandbox.core._is_herd_instance", return_value=False), \
        mock.patch.object(docker, "_compose_base", return_value=["docker", "compose", "-p", project, "-f", compose_file]), \
        mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None), \
        mock.patch.object(docker, "_require_local_docker_runtime"), \
        mock.patch("sandbox.core.remove_exec_container", side_effect=failing_remove if mode == "fail-rm" else real_remove):
    timeout, exhausted = runtime._durable_exec_budget(None)
    assert not exhausted
    result = runtime_service({}).invoke(OperationRequest(home, "exec", arguments={
        "argv": ["sleep", "300"], "timeout": timeout,
        "receipt": os.environ["SANDBOX_DURABLE_EXEC_RECEIPT"],
        "job_id": os.environ["SANDBOX_DURABLE_JOB_ID"]}))
    print(json.dumps({"ok": result.ok, **dict(result.data)}))
'''


def _docker_image():
    if shutil.which("docker") is None:
        return None
    listed = subprocess.run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                            capture_output=True, text=True, timeout=30)
    images = [line for line in listed.stdout.splitlines() if line and "<none>" not in line]
    for preferred in ("busybox:latest", "alpine:latest"):
        if preferred in images:
            return preferred
    return next((image for image in images if image.startswith("wordpress:")), None)


@unittest.skipUnless(sys.platform.startswith("linux") and _docker_image(), "needs Linux Docker")
class RealDockerDurableExecTests(unittest.TestCase):
    """A durable WordPress exec job on the real engine, in a throwaway project."""

    def setUp(self):
        self.image = _docker_image()
        self.tag = uuid.uuid4().hex[:10]
        self.project = f"sandbox-exec-test-{self.tag}"
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.compose_file = Path(self.temp) / "compose.yml"
        self.compose_file.write_text(
            "services:\n  wp:\n"
            f"    image: {self.image}\n    cpus: 2\n    mem_limit: 3g\n"
            "    command: [\"true\"]\n")
        self.neighbour = f"sandbox-exec-test-neighbour-{self.tag}"
        subprocess.run(["docker", "run", "-d", "--name", self.neighbour, "--cpus", "1",
                        "--memory", "256m", "--entrypoint", "sleep", self.image, "600"],
                       check=True, capture_output=True, timeout=120)
        self.addCleanup(self._clean)
        self.driver = Path(self.temp) / "driver.py"
        self.driver.write_text(_DRIVER.replace("REPO", repr(str(REPO))))

    def _clean(self):
        names = subprocess.run(["docker", "ps", "-aq", "--filter", f"name={self.tag}"],
                               capture_output=True, text=True, timeout=30).stdout.split()
        names += self._exec_containers()
        if names:
            subprocess.run(["docker", "rm", "-f", *names], capture_output=True, timeout=60)
        subprocess.run(["docker", "compose", "-p", self.project, "-f", str(self.compose_file),
                        "down", "--remove-orphans"], capture_output=True, timeout=120)

    def _exec_containers(self):
        return subprocess.run(["docker", "ps", "-aq", "--filter",
                               f"label=com.docker.compose.project={self.project}"],
                              capture_output=True, text=True, timeout=30).stdout.split()

    def _listed(self, name):
        return subprocess.run(["docker", "ps", "-a", "--filter", f"name=^/?{name}$",
                               "--format", "{{.Names}}"], capture_output=True, text=True,
                              timeout=30).stdout.strip()

    def _run(self, mode):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id, state = _submit_and_wait(
            service, self.temp, "wordpress-exec",
            (sys.executable, str(self.driver), mode, self.project, str(self.compose_file), self.temp),
            25, label=mode, wait=120)
        receipt = json.loads((Path(self.temp) / "jobs" / job_id / "exec-container.json").read_text())
        return repository, job_id, state, receipt

    def test_timed_out_exec_removes_its_container_and_spares_its_neighbour(self):
        repository, job_id, state, receipt = self._run("normal")
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("timed_out", 124), state)
        self.assertEqual((receipt["state"], receipt["removed_verified"]), ("removed", True))
        self.assertEqual(self._listed(receipt["container"]), "")
        self.assertEqual(self._listed(self.neighbour), self.neighbour)
        running = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", self.neighbour],
                                 capture_output=True, text=True, timeout=30).stdout.strip()
        self.assertEqual(running, "true")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_failed_container_removal_keeps_the_lease(self):
        repository, job_id, state, receipt = self._run("fail-rm")
        self.assertEqual(state["lifecycle"], "cancelling", state)
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertEqual(_fences(repository, job_id), 1)
        self.assertEqual(self._listed(receipt["container"]), receipt["container"])
        self.assertEqual(_leases(repository, job_id), 1)
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)


class RemoteDescriptorTransferTests(unittest.TestCase):
    """Remote exec admits only descriptors the exact-tree deploy will carry."""

    class Submitted(Exception):
        pass

    def setUp(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.directory = Path(directory)
        environment = mock.patch.dict(os.environ, {"SANDBOX_HOME": str(self.directory / "home")})
        environment.start()
        self.addCleanup(environment.stop)

    def _git(self, root, *argv):
        subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *argv],
                       cwd=root, check=True, capture_output=True, timeout=30)

    def _repo(self, name="project"):
        root = self.directory / name
        root.mkdir()
        self._git(root, "init", "-q")
        (root / "README").write_text("x\n")
        self._git(root, "add", "README")
        self._git(root, "commit", "-q", "-m", "init")
        return root

    def _write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"kind": "wordpress"}))

    def _exec(self, root):
        transport = mock.Mock()
        transport.return_value.submit.side_effect = self.Submitted
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda _request: _target(root, kind="remote", remote="vps"))}
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.transports.remote_jobs.RemoteJobTransport", transport), \
                mock.patch("sys.stderr", io.StringIO()):
            runtime.cmd_exec({}, _args(project_dir=str(root), remote="vps", detach=True))

    def _refused(self, root, expected):
        with self.assertRaises(SystemExit):
            self._exec(root)
        self.assertIn(expected, runtime._remote_descriptor_refusal(str(root)))

    def _carried_by_the_real_overlay(self, root, relative):
        from sandbox.core._remote import capture_uncommitted, snapshot_dirty_overlay
        overlay = snapshot_dirty_overlay(root, *capture_uncommitted(root))
        if overlay["archive"]:
            with tarfile.open(fileobj=io.BytesIO(overlay["archive"])) as archive:
                if relative in archive.getnames():
                    return True
        return subprocess.run(["git", "cat-file", "-e", f"HEAD:{relative}"], cwd=root,
                              capture_output=True).returncode == 0

    def test_committed_untracked_and_symlinked_descriptors_are_admitted_and_carried(self):
        nested = self._repo("nested")
        self._write(nested / ".config" / "sandbox" / "sandbox.config.json")
        self._git(nested, "add", ".config/sandbox/sandbox.config.json")
        self._git(nested, "commit", "-q", "-m", "config")
        untracked = self._repo("untracked")
        self._write(untracked / "sandbox.config.json")
        linked = self._repo("linked")
        self._write(linked / "config" / "real.json")
        (linked / "sandbox.config.json").symlink_to("config/real.json")
        self._git(linked, "add", "config/real.json", "sandbox.config.json")
        self._git(linked, "commit", "-q", "-m", "link")
        for root, relative in ((nested, ".config/sandbox/sandbox.config.json"),
                               (untracked, "sandbox.config.json"),
                               (linked, "config/real.json")):
            with self.subTest(root=root.name):
                self.assertIsNone(runtime._remote_descriptor_refusal(str(root)))
                self.assertTrue(self._carried_by_the_real_overlay(root, relative))

    def test_ignored_descriptor_is_refused_before_transfer(self):
        root = self._repo()
        (root / ".gitignore").write_text("sandbox.config.json\n")
        self._git(root, "add", ".gitignore")
        self._git(root, "commit", "-q", "-m", "ignore")
        self._write(root / "sandbox.config.json")
        self._refused(root, "not carried to the remote")

    def test_ignored_symlink_to_a_tracked_file_is_refused(self):
        root = self._repo()
        self._write(root / "real.json")
        (root / ".gitignore").write_text("sandbox.config.json\n")
        self._git(root, "add", "real.json", ".gitignore")
        self._git(root, "commit", "-q", "-m", "real")
        (root / "sandbox.config.json").symlink_to("real.json")
        self._refused(root, "not carried to the remote")

    def test_untracked_symlink_descriptor_is_refused(self):
        root = self._repo()
        self._write(root / "real.json")
        self._git(root, "add", "real.json")
        self._git(root, "commit", "-q", "-m", "real")
        (root / "sandbox.config.json").symlink_to("real.json")
        self._refused(root, "does not accept symbolic links")

    def test_committed_absolute_symlink_is_refused(self):
        root = self._repo()
        outside = self.directory / "outside.json"
        self._write(outside)
        (root / "sandbox.config.json").symlink_to(outside)
        self._git(root, "add", "sandbox.config.json")
        self._git(root, "commit", "-q", "-m", "absolute link")
        self._refused(root, "does not resolve inside the checkout")

    def test_project_below_the_checkout_root_is_refused(self):
        checkout = self._repo()
        site = checkout / "site"
        self._write(site / "sandbox.config.json")
        self._git(checkout, "add", "site/sandbox.config.json")
        self._git(checkout, "commit", "-q", "-m", "site")
        self._refused(site, "inside the Git checkout")

    def test_directory_that_is_not_a_git_checkout_is_refused(self):
        root = self.directory / "plain"
        self._write(root / "sandbox.config.json")
        self._refused(root, "not a Git checkout")

    def test_descriptor_in_an_uninitialised_submodule_is_refused(self):
        module = self.directory / "module"
        module.mkdir()
        self._git(module, "init", "-q")
        (module / "README").write_text("m\n")
        self._git(module, "add", "README")
        self._git(module, "commit", "-q", "-m", "module")
        root = self._repo()
        self._git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                  str(module), ".config/sandbox")
        self._git(root, "commit", "-q", "-m", "submodule")
        self._git(root, "submodule", "deinit", "-q", "-f", ".config/sandbox")
        self._write(root / ".config" / "sandbox" / "sandbox.config.json")
        self._refused(root, "not carried to the remote")

    def test_shared_home_descriptor_is_refused_before_transfer(self):
        from sandbox.config.descriptors import shared_config_home
        root = self._repo()
        self._write(shared_config_home(root) / "sandbox.config.json")
        self._refused(root, "shared config home")


class RemoteWordPressExecProbeTests(unittest.TestCase):
    def _exec(self, probe):
        transport = mock.Mock()
        transport.return_value.submit.side_effect = RuntimeError("submitted")
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda _request: _target("/projects/a", kind="remote", remote="vps"))}
        errors = io.StringIO()
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.config.descriptors.primary_config",
                           return_value=Path("/projects/a/sandbox.config.json")), \
                mock.patch.object(runtime, "_remote_descriptor_refusal", return_value=None), \
                mock.patch.object(runtime, "_wordpress_exec_selected", return_value=True), \
                mock.patch("sandbox.core._remote.get_remote", return_value={"host": "vps"}), \
                mock.patch("sandbox.core._remote.remote_sb_path", return_value="/home/u/sandbox/sb-src/sb"), \
                mock.patch("sandbox.core._remote.ssh_run", return_value=probe) as ssh, \
                mock.patch("sandbox.transports.remote_jobs.RemoteJobTransport", transport), \
                mock.patch("sys.stderr", errors):
            try:
                runtime.cmd_exec({}, _args(remote="vps", detach=True))
            except SystemExit:
                return "refused", errors.getvalue(), ssh
            except RuntimeError as exc:
                return str(exc), errors.getvalue(), ssh
        return "returned", errors.getvalue(), ssh

    def test_an_old_remote_is_refused_before_staging_with_the_migrate_remedy(self):
        outcome, errors, ssh = self._exec(SimpleNamespace(returncode=2, stdout="", stderr="usage"))
        self.assertEqual(outcome, "refused")
        self.assertIn("sb remote service migrate vps", errors)
        self.assertIn("exec --wordpress-exec-contract", ssh.call_args.args[1])

    def test_a_supporting_remote_proceeds_to_submission(self):
        outcome, _errors, _ssh = self._exec(SimpleNamespace(
            returncode=0, stdout=runtime.WORDPRESS_EXEC_CONTRACT + "\n", stderr=""))
        self.assertEqual(outcome, "submitted")

    def test_the_contract_probe_answers_before_instance_routing(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertTrue(runtime._exec_preconfiguration(SimpleNamespace(wordpress_exec_contract=True)))
        self.assertEqual(out.getvalue().strip(), runtime.WORDPRESS_EXEC_CONTRACT)
        self.assertFalse(runtime._exec_preconfiguration(SimpleNamespace(wordpress_exec_contract=False)))


class AttachedLocalExecTests(unittest.TestCase):
    def _run(self, *, as_json, state=None, pages=None):
        from sandbox.jobs.models import OutputQuery
        state = state or {"lifecycle": "failed", "exit_code": 23}

        def read_output(_job_id, query=None):
            if query is None:
                return {"data": "out\nerr\n", "has_more": False, "cursor": "c"}
            self.assertIsInstance(query, OutputQuery)
            if pages is not None:
                index = int(query.cursor or 0)
                return {"data": pages[index], "has_more": index + 1 < len(pages),
                        "cursor": str(index + 1)}
            return {"data": {"stdout": "out\n", "stderr": "err\n"}[query.stream],
                    "has_more": False, "cursor": "c"}

        service = SimpleNamespace(submit=lambda _s: {"job_id": "c" * 32},
                                  get=lambda _id: state, read_output=read_output)
        dependencies = {"target_service": SimpleNamespace(resolve=lambda _request: _target("/projects/a")),
                        "job_service": service}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.application.context.managed_native_project_selected", return_value=False), \
                mock.patch("sandbox.config.descriptors.primary_config",
                           return_value=Path("/projects/a/sandbox.config.json")), \
                mock.patch("sandbox.config.descriptors.discover_project_kind", return_value="wordpress"), \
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

    def test_attached_reads_are_bounded_and_say_how_to_resume(self):
        page = "x" * 600_000
        code, out, err = self._run(as_json=False, pages=[page] * 5)
        self.assertEqual(code, 23)
        self.assertEqual(len(out), 2 * len(page))
        self.assertIn("--stream stdout --cursor 2", err)

    def test_deadline_expiry_exits_124_and_signals_exit_128_plus_n(self):
        for state, expected in (({"lifecycle": "timed_out", "exit_code": -15}, 124),
                                ({"lifecycle": "timed_out", "exit_code": 137}, 124),
                                ({"lifecycle": "failed", "exit_code": -9}, 137)):
            with self.subTest(state=state):
                code, _out, _err = self._run(as_json=False, state=state)
                self.assertEqual(code, expected)


if __name__ == "__main__":
    unittest.main()
