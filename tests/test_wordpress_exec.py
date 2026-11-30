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


JOB = "c" * 32
CONTAINER = "sandbox-exec-" + JOB
NONCE = "b" * 32
DAEMON = {"endpoint": "unix:///fake-docker.sock", "daemon_id": "FAKE-DAEMON"}
BINDING = {"container": CONTAINER, "binding": NONCE, "token_sha256": "0" * 64, **DAEMON}


def _removed(_binding, **_kwargs):
    return {"removed_verified": True, "removed": ["c0ffee"], "detail": None}


@contextlib.contextmanager
def _wordpress_instance(directory, **extra):
    import sandbox_core as sc
    with mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
            mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
            mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
            mock.patch("sandbox.core._is_herd_instance", return_value=False):
        yield


@contextlib.contextmanager
def _exec_job(directory, job=JOB, kind="wordpress-exec", refusal=None, daemon=DAEMON):
    """The environment a wordpress-exec supervisor gives its child, launch authorized."""
    from sandbox.jobs import exec_cessation
    receipt = Path(directory) / "exec-container.json"
    with mock.patch.dict(os.environ, {
            "SANDBOX_DURABLE_JOB_ID": job, "SANDBOX_DURABLE_EXECUTION_KIND": kind,
            "SANDBOX_DURABLE_EXEC_RECEIPT": str(receipt),
            "SANDBOX_DURABLE_EXEC_GATE_FD": "97",
            "SANDBOX_DURABLE_EXEC_REGISTRY": str(Path(directory) / "registry.sqlite"),
            "SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 600)}), \
            mock.patch.object(exec_cessation, "read_gate", return_value="t" * 32), \
            mock.patch.object(exec_cessation, "verify_launch", return_value=(
                (None, refusal) if refusal else (BINDING, None))), \
            mock.patch.object(exec_cessation, "daemon_identity", return_value=daemon):
        yield receipt


def _docker_calls(code=0, stdout="child stdout\n", stderr="child stderr\n"):
    def call(_endpoint, *args, **_kwargs):
        if args[0] == "wait":
            return SimpleNamespace(returncode=0, stdout=f"{code}\n", stderr="", termination_reason=None)
        if args[0] == "logs":
            return SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr, termination_reason=None)
        raise AssertionError(args)
    return call


class WordPressExecTests(unittest.TestCase):
    def test_exec_runs_argv_as_the_command_of_the_jobs_labelled_container(self):
        for code in (0, 23):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), _exec_job(directory), \
                    mock.patch("sandbox.core.exec_remove_owned", side_effect=_removed) as remove, \
                    mock.patch("sandbox.core.exec_owned_containers", return_value=["c0ffee"]), \
                    mock.patch("sandbox.core.exec_docker", side_effect=_docker_calls(code)) as docker, \
                    mock.patch("sandbox.core.compose", return_value=SimpleNamespace(
                        returncode=0, stdout="", stderr="", termination_reason=None)) as compose:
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
            self.assertEqual(args[:6], ("run", "-d", "--no-deps", "-T", "--name", CONTAINER))
            self.assertEqual(args[6:10], ("--label", "sandbox.job=" + JOB,
                                          "--label", "sandbox.job.binding=" + NONCE))
            self.assertEqual(args[10:], ("--entrypoint", "php", "wp", "-r", "echo 'argv with spaces';"))
            self.assertEqual((kwargs["instance"], kwargs["check"]), ("wp-unit", False))
            self.assertLessEqual(kwargs["timeout"], 45)
            # Wait and logs address the container by ID on the recorded daemon.
            self.assertEqual([call.args[:3] for call in docker.call_args_list],
                             [(DAEMON["endpoint"], "wait", "c0ffee"),
                              (DAEMON["endpoint"], "logs", "c0ffee")])
            remove.assert_called_once_with(BINDING)
            self.assertTrue(result.data["container_removed"])

    def test_no_container_starts_outside_a_wordpress_exec_job(self):
        cases = {"direct call": None, "runtime-exec job from an older controller": "runtime-exec"}
        for case, kind in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), contextlib.ExitStack() as stack, \
                    mock.patch("sandbox.core.compose") as compose:
                for variable in ("SANDBOX_DURABLE_JOB_ID", "SANDBOX_DURABLE_EXECUTION_KIND",
                                 "SANDBOX_DURABLE_EXEC_RECEIPT", "SANDBOX_DURABLE_DEADLINE_AT",
                                 "SANDBOX_DURABLE_EXEC_GATE_FD", "SANDBOX_DURABLE_EXEC_REGISTRY"):
                    stack.enter_context(mock.patch.dict(os.environ))
                    os.environ.pop(variable, None)
                if kind is not None:
                    stack.enter_context(_exec_job(directory, kind=kind))
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": ["true"], "timeout": 45}))
            self.assertFalse(result.ok)
            self.assertEqual(result.data["reason"]["code"], "wordpress_exec_requires_job")
            compose.assert_not_called()

    def test_an_unauthorized_launch_or_another_daemon_starts_nothing(self):
        cases = {"token refused": {"refusal": "the launch token does not match the job's binding"},
                 "daemon changed": {"daemon": {**DAEMON, "daemon_id": "OTHER"}},
                 "daemon unavailable": {"daemon": None}}
        for case, options in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), _exec_job(directory, **options) as receipt, \
                    mock.patch("sandbox.core.compose") as compose:
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": ["true"], "timeout": 45}))
                record = json.loads(receipt.read_text())
            self.assertFalse(result.ok)
            self.assertEqual(result.data["reason"]["code"], "wordpress_exec_launch_refused")
            self.assertEqual(record["outcome"], "refused")
            compose.assert_not_called()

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


# Stands in for the docker CLI and daemon, keeping containers as folders:
# `compose ... run -d ... --label K=V --entrypoint E wp ARGS` starts
# [E, *ARGS] in a new session (a container outlives its client), and ps,
# inspect, wait, logs and rm act on those folders by ID.
_FAKE_DOCKER = r"""
import json, os, shutil, signal, subprocess, sys, time, uuid
from pathlib import Path
state = Path(os.environ["FAKE_DOCKER_STATE"])
argv = sys.argv[1:]
def labels(folder):
    return json.loads((folder / "labels.json").read_text())
if argv[:1] == ["compose"] and "run" in argv:
    rest = argv[argv.index("run") + 1:]
    found = dict(rest[i + 1].split("=", 1) for i, item in enumerate(rest) if item == "--label")
    command = [rest[rest.index("--entrypoint") + 1], *rest[rest.index("wp") + 1:]]
    folder = state / uuid.uuid4().hex
    folder.mkdir(parents=True)
    (folder / "labels.json").write_text(json.dumps(found))
    child = subprocess.Popen(["sh", "-c", '"$@"; echo $? > "$CODE.tmp"; mv "$CODE.tmp" "$CODE"', "sh",
                              *command], stdout=open(folder / "out", "wb"),
                             stderr=open(folder / "err", "wb"), start_new_session=True,
                             env={**os.environ, "CODE": str(folder / "code")})
    (folder / "pid").write_text(str(child.pid))
    print(folder.name)
elif argv[0] == "context":
    print("unix:///fake-docker.sock")
elif argv[0] == "info":
    print("FAKE-DAEMON")
elif argv[0] == "ps":
    key, value = argv[argv.index("--filter") + 1][len("label="):].split("=", 1)
    for folder in sorted(state.iterdir()) if state.is_dir() else ():
        if labels(folder).get(key) == value:
            print(folder.name)
elif argv[0] == "inspect":
    key = argv[argv.index("--format") + 1].split('"')[1]
    print(labels(state / argv[-1]).get(key, ""))
elif argv[0] == "wait":
    while not (state / argv[1] / "code").exists():
        time.sleep(0.05)
    print((state / argv[1] / "code").read_text().strip())
elif argv[0] == "logs":
    sys.stdout.buffer.write((state / argv[1] / "out").read_bytes())
    sys.stderr.buffer.write((state / argv[1] / "err").read_bytes())
elif argv[0] == "rm":
    if os.environ.get("FAKE_DOCKER_RM_FAILS"):
        sys.exit(1)
    folder = state / argv[-1]
    try:
        os.killpg(int((folder / "pid").read_text()), signal.SIGKILL)
    except (OSError, ValueError):
        pass
    shutil.rmtree(folder, ignore_errors=True)
else:
    sys.exit(1)
"""


def _fake_docker(directory, **environment):
    """The fake ``docker`` first on PATH, with its container folder."""
    folder = Path(directory) / "fake-docker"
    folder.mkdir(exist_ok=True)
    script = folder / "docker"
    script.write_text(f"#!{sys.executable}\n" + _FAKE_DOCKER)
    script.chmod(0o755)
    state = Path(directory) / "fake-containers"
    return state, mock.patch.dict(os.environ, {
        "PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_DOCKER_STATE": str(state), **environment})


def _kill_fake_containers(state):
    for folder in state.iterdir() if state.is_dir() else ():
        with contextlib.suppress(OSError, ValueError):
            os.killpg(int((folder / "pid").read_text()), signal.SIGKILL)


class WordPressExecContainerTests(unittest.TestCase):
    """Run real children through compose() and the fake docker on PATH."""

    def _exec(self, argv, timeout, **environment):
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory:
            state, on_path = _fake_docker(directory, **environment)
            self.addCleanup(_kill_fake_containers, state)
            with on_path, _wordpress_instance(directory), _exec_job(directory) as receipt, \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch.object(docker, "_compose_base", return_value=["docker", "compose"]), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": list(argv), "timeout": timeout}))
                record = json.loads(receipt.read_text())
                left = sorted(item.name for item in state.iterdir()) if state.is_dir() else []
                _kill_fake_containers(state)
        return result, left, record

    def test_oversized_streams_are_bounded(self):
        result, left, _ = self._exec([sys.executable, "-c",
            "import sys\n"
            "chunk = 'o' * 65536\n"
            "for _ in range(48): sys.stdout.write(chunk)\n"
            "for _ in range(48): sys.stderr.write(chunk.replace('o', 'e'))\n"], timeout=60)
        self.assertEqual(result.data["exit_code"], 0)
        for stream in ("stdout", "stderr"):
            self.assertLessEqual(len(result.data[stream].encode()), 1_048_576 + 64)
            self.assertTrue(result.data.get(f"{stream}_truncated"), stream)
        self.assertEqual(left, [])

    def test_child_streams_stay_apart_and_its_exit_status_survives(self):
        result, left, record = self._exec(["sh", "-c", "echo out; echo err >&2; exit 23"], timeout=60)
        self.assertEqual((result.data["stdout"], result.data["stderr"]), ("out\n", "err\n"))
        self.assertEqual(result.data["exit_code"], 23)
        self.assertEqual(record, {"schema": 1, "state": "finished", "outcome": "completed",
                                  "exit_code": 23})
        self.assertEqual(left, [])

    def test_timeout_keeps_partial_output_and_removes_the_labelled_container(self):
        result, left, record = self._exec(
            ["sh", "-c", "echo out-before; echo err-before >&2; exec sleep 30"], timeout=2)
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 124)
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertIn("out-before", result.data["stdout"])
        self.assertIn("err-before", result.data["stderr"])
        self.assertEqual(result.data["container"], CONTAINER)
        self.assertEqual(left, [])
        self.assertEqual(record, {"schema": 1, "state": "finished",
                                  "outcome": "deadline_exceeded", "exit_code": None})

    def test_sigterm_removes_the_container_and_reports_cancelled(self):
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        self.addCleanup(timer.cancel)
        result, left, _ = self._exec(["sleep", "30"], timeout=30)
        self.assertEqual(result.data["reason"]["code"], "exec_cancelled")
        self.assertEqual(result.data["exit_code"], 130)
        self.assertEqual(left, [])

    def test_unverified_removal_is_reported_not_ok(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_RM_FAILS="1")
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "exec_container_unverified")
        self.assertIn(f"sb job-reconcile --job-id {JOB}", result.data["stderr"])
        self.assertEqual(len(left), 1)
        # The receipt reports the outcome only; it never claims a removal.
        self.assertEqual(record, {"schema": 1, "state": "finished", "outcome": "completed",
                                  "exit_code": 0})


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

    def test_in_instance_reserves_cleanup_time_and_passes_no_container_handle(self):
        os.environ.update({"SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 100),
                           "SANDBOX_DURABLE_EXEC_RECEIPT": "/tmp/receipt.json",
                           "SANDBOX_DURABLE_JOB_ID": "d" * 32})
        runtime.cmd_exec({}, _args(in_instance=True, local=True, json=False, timeout=100,
                                   resolved_instance="a-qa", label="qa"))
        arguments = self.service.invoke.call_args.args[0].arguments
        self.assertTrue(75 <= arguments["timeout"] <= 80, arguments["timeout"])
        # The adapter takes the container and receipt from the supervisor's
        # environment only, never from caller arguments.
        self.assertEqual(set(arguments), {"argv", "timeout"})

    def test_in_instance_without_time_for_cleanup_starts_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            os.environ.update({"SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 10),
                               "SANDBOX_DURABLE_EXEC_RECEIPT": str(receipt),
                               "SANDBOX_DURABLE_JOB_ID": JOB})
            with self.assertRaises(SystemExit) as raised:
                runtime.cmd_exec({}, _args(in_instance=True, local=True, json=False,
                                           resolved_instance="a-qa", label="qa"))
            record = json.loads(receipt.read_text())
        self.assertEqual(raised.exception.code, 124)
        self.service.invoke.assert_not_called()
        self.assertEqual(record, {"schema": 1, "state": "not_started",
                                  "outcome": "deadline_exceeded", "exit_code": 124})

    def test_durable_local_names_the_one_resolved_instance(self):
        runtime.cmd_exec({}, _args(local=True, detach=True, label="qa"))
        submission = self.submissions[0]
        argv = submission.argv
        self.assertEqual(submission.kind, "wordpress-exec")
        self.assertEqual(argv[argv.index("--instance") + 1], "a-qa")
        self.assertEqual(argv[argv.index("--label") + 1], "qa")
        self.assertEqual(argv[argv.index("--project-dir") + 1], "/projects/a")
        self.assertEqual(argv[-3:], ("--", "npm", "test"))
        # The workspace label stays the lease key (workspace protection).
        self.assertEqual(submission.workspace_label, "default")

    def test_workspace_aliases_of_one_instance_share_one_instance_lock(self):
        from sandbox.jobs import exec_cessation
        for workspace in ("one", "two"):
            self.dependencies["target_service"] = SimpleNamespace(
                resolve=lambda _request, w=workspace: SimpleNamespace(
                    **{**vars(_target("/projects/a")), "workspace_label": w}))
            runtime.cmd_exec({}, _args(local=True, detach=True, label="qa", workspace=workspace))
        self.assertEqual([item.workspace_label for item in self.submissions], ["one", "two"])
        keys = {exec_cessation.row_lock_key({"project_root": item.project_root,
                                             "submission_json": json.dumps({"argv": list(item.argv)})})
                for item in self.submissions}
        self.assertEqual(keys, {exec_cessation.instance_lock_key("/projects/a", "qa")})

    def test_bare_exec_of_a_wordpress_project_runs_as_a_durable_job(self):
        self.dependencies["job_service"] = SimpleNamespace(
            submit=lambda s: self.submissions.append(s) or {"job_id": "a" * 32},
            get=lambda _id: {"lifecycle": "succeeded", "exit_code": 0},
            read_output=lambda _id, query=None: {"data": "", "has_more": False, "cursor": None})
        runtime.cmd_exec({}, _args(json=False, label="qa"))
        self.assertEqual(self.submissions[0].kind, "wordpress-exec")
        self.service.invoke.assert_not_called()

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


_FAKE_DAEMON = ('case "$1" in context) echo unix:///fake-docker.sock; exit 0;; '
                'info) echo FAKE-DAEMON; exit 0;; esac\n')


def _docker_on_path(directory, mode):
    """A ``docker`` first on PATH. ``absent`` answers for one daemon with no
    container; ``ps-fails`` cannot list; ``present`` lists a container whose
    label it cannot match; ``broken`` fails everything; ``rm-fails`` refuses
    only ``rm`` and passes the rest to the real CLI; ``slow-create`` starts
    ``compose run`` in a detached session after 15 s (a plugin that outlives
    the docker CLI), recording its PID in ``slow-create.pid``."""
    real = shutil.which("docker") or "/usr/bin/docker"
    folder = Path(directory) / f"docker-{mode}"
    bodies = {
        "absent": _FAKE_DAEMON + 'case "$1" in rm) echo "No such container" >&2; exit 1;; esac\nexit 0\n',
        "ps-fails": _FAKE_DAEMON + 'echo "cannot list" >&2\nexit 1\n',
        "present": _FAKE_DAEMON + 'case "$1" in ps) echo deadbeef;; inspect) echo another;; esac\nexit 0\n',
        "broken": 'echo "docker is unavailable" >&2\nexit 1\n',
        "rm-fails": f'if [ "$1" = rm ]; then echo "simulated rm -f failure" >&2; exit 1; fi\nexec {real} "$@"\n',
        "slow-create": (
            'case " $* " in *" compose "*" run "*)\n'
            f'  setsid sh -c \'sleep 15; exec "$0" "$@"\' {real} "$@" </dev/null >/dev/null 2>&1 &\n'
            f'  echo $! > {folder}/slow-create.pid\n'
            '  exec sleep 300;;\nesac\n'
            f'exec {real} "$@"\n'),
    }
    folder.mkdir(exist_ok=True)
    script = folder / "docker"
    script.write_text("#!/bin/sh\n" + bodies[mode])
    script.chmod(0o755)
    return mock.patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"})


def _container_receipt(record, exit_code):
    body = json.dumps({"schema": 1, **record}).replace("CONTAINER", "sandbox-exec-$SANDBOX_DURABLE_JOB_ID")
    return ("/bin/sh", "-c", f"printf '%s' \"{body.replace(chr(34), chr(92) + chr(34))}\" > "
            f'"$SANDBOX_DURABLE_EXEC_RECEIPT"; exit {exit_code}')


def _events(repository, job_id, kind):
    with repository.transaction() as connection:
        return [json.loads(row[0]) for row in connection.execute(
            "SELECT payload_json FROM job_events WHERE job_id=? AND kind=? ORDER BY sequence",
            (job_id, kind)).fetchall()]


class ExecHandoffSupervisorTests(unittest.TestCase):
    """The real supervisor, with a shell standing in for the exec child."""

    PRINT_ENV = ('printf "%s|%s|%s|%s" "${SANDBOX_DURABLE_DEADLINE_AT:-}" '
                 '"${SANDBOX_DURABLE_EXEC_RECEIPT:-}" "${SANDBOX_DURABLE_EXEC_GATE_FD:-}" '
                 '"${SANDBOX_DURABLE_EXEC_REGISTRY:-}"')

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)

    def test_only_wordpress_exec_jobs_see_the_handoff_environment(self):
        repository, service = _real_service(self.temp)
        self.addCleanup(repository.close)
        started = time.time()
        with _docker_on_path(self.temp, "absent"):
            plain, _ = _submit_and_wait(service, self.temp, "exec", ("/bin/sh", "-c", self.PRINT_ENV), 40,
                                        label="plain")
            wordpress, _ = _submit_and_wait(service, self.temp, "wordpress-exec",
                                            ("/bin/sh", "-c", self.PRINT_ENV), 40, label="wp")
        self.assertEqual(service.read_output(plain)["data"], "|||")
        deadline, receipt, gate, registry = service.read_output(wordpress)["data"].split("|")
        self.assertTrue(started + 35 <= float(deadline) <= time.time() + 40, deadline)
        self.assertTrue(receipt.endswith("exec-container.json"), receipt)
        self.assertTrue(gate.isdigit(), gate)
        self.assertEqual(Path(registry), Path(repository.path))

    def _receipt_job(self, record, exit_code, docker="absent", label=None):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, docker):
            job_id, state = _submit_and_wait(service, self.temp, "wordpress-exec",
                                             _container_receipt(record, exit_code), 40,
                                             label=label or "w" + uuid.uuid4().hex[:8])
        return repository, job_id, state

    def test_the_binding_names_the_daemon_and_the_launch_follows_the_child_identity(self):
        repository, job_id, state = self._receipt_job({"outcome": "completed", "exit_code": 0}, 0)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        (bound,) = _events(repository, job_id, "exec_container_bound")
        self.assertEqual((bound["daemon_id"], bound["endpoint"]),
                         ("FAKE-DAEMON", "unix:///fake-docker.sock"))
        self.assertRegex(bound["binding"], "^[0-9a-f]{32}$")
        self.assertRegex(bound["token_sha256"], "^[0-9a-f]{64}$")
        self.assertNotIn("token", bound)
        (authorized,) = _events(repository, job_id, "exec_launch_authorized")
        self.assertEqual(authorized["binding"], bound["binding"])
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual((proof["binding"], proof["source"]), (bound["binding"], "docker"))

    def test_a_deadline_stop_is_timed_out_but_an_argv_exit_124_is_failed(self):
        _, _, stopped = self._receipt_job({"outcome": "deadline_exceeded", "exit_code": 124}, 124)
        repository, job_id, own = self._receipt_job({"outcome": "completed", "exit_code": 124}, 124)
        self.assertEqual((stopped["lifecycle"], stopped["exit_code"]), ("timed_out", 124))
        self.assertEqual((own["lifecycle"], own["exit_code"]), ("failed", 124))
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_forged_receipt_is_not_a_proof(self):
        # The child claims the container is gone; Docker still lists one.
        repository, job_id, state = self._receipt_job(
            {"container": "CONTAINER", "state": "removed", "removed_verified": True,
             "outcome": "completed", "exit_code": 0}, 0, docker="present")
        self.assertEqual(state["lifecycle"], "cancelling", state)
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_a_child_that_never_reports_keeps_the_lease_when_docker_cannot_answer(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "ps-fails"):
            job_id, state = _submit_and_wait(service, self.temp, "wordpress-exec",
                                             ("/bin/sh", "-c", "exit 0"), 40)
        self.assertEqual(state["lifecycle"], "cancelling")
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_a_daemon_that_cannot_be_identified_fails_before_launch(self):
        marker = Path(self.temp) / "ran"
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "broken"):
            job_id, state = _submit_and_wait(service, self.temp, "wordpress-exec",
                                             ("touch", str(marker)), 40)
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("failed", "exec_daemon_unavailable"))
        self.assertFalse(marker.exists())
        self.assertEqual(_events(repository, job_id, "exec_container_bound"), [])
        self.assertEqual(_leases(repository, job_id), 0)


def _accepted_job(temp, kind="wordpress-exec", label="default", argv=("true",)):
    """A job admitted with its lease, moved to running, with no supervisor."""
    from sandbox.application.job_service import JobService
    from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
    from sandbox.jobs.registry import JobRepository
    from sandbox.jobs.scheduler import JobScheduler
    from sandbox.jobs.storage import JobStorage
    repository = JobRepository(Path(temp) / "registry.sqlite")
    scheduler = JobScheduler(repository, min_free_disk_mb=0, min_free_memory_mb=0)
    service = JobService(repository, JobStorage(temp, free_disk_reserve=0), None,
                         launcher=lambda *_a, **_k: None, scheduler=scheduler)
    job_id = service.submit(JobSubmission(kind, temp, "p", "local", label, tuple(argv), 60,
                                          SourceIdentity("source")))["job_id"]
    repository.transition(job_id, Lifecycle.RUNNING)
    return repository, service, job_id


def _dead_process_identity(repository, job_id, *, child=False):
    """Record a supervisor (and child) that have exited, as after a crash."""
    from sandbox.jobs.process import capture_process_identity
    process = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
    identity = capture_process_identity(process.pid)
    process.wait()
    repository.put_process_identity(job_id, host_boot_id=identity.host_boot_id,
        supervisor_pid=identity.pid, supervisor_start_identity=identity.start_identity,
        supervisor_nonce_hash="0" * 64,
        **({"child_pid": identity.pid, "child_pgid": identity.pid,
            "child_start_identity": identity.start_identity} if child else {}))


def _proof(binding, **extra):
    return {"binding": binding["binding"], "removed_verified": True, "source": "docker", **extra}


class ExecCessationGuardTests(unittest.TestCase):
    """The registry's one terminal and release guard, and the lease reaper."""

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)

    def _bound(self, **options):
        from sandbox.jobs import exec_cessation
        repository, service, job_id = _accepted_job(self.temp, **options)
        self.addCleanup(repository.close)
        binding, token = exec_cessation.bind(repository, job_id, DAEMON)
        return repository, service, job_id, binding, token

    def test_a_bound_job_ends_and_frees_its_lease_only_after_a_valid_proof(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id, binding, _ = self._bound()
        with self.assertRaises(ValueError):
            repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason="supervisor_lost")
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)
        self.assertTrue(exec_cessation.record_proof(repository, job_id, _proof(binding), generation=0))
        repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason="supervisor_lost")
        repository.release_leases(job_id)
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_forged_or_stale_proof_is_rejected(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id, binding, _ = self._bound()
        # Another container, another binding, an unverified result.
        for forged in ({"container": "sandbox-exec-" + "f" * 32, "removed_verified": True},
                       _proof({"binding": "f" * 32}), {**_proof(binding), "removed_verified": False}):
            with self.subTest(proof=forged):
                self.assertFalse(exec_cessation.record_proof(repository, job_id, forged, generation=0))
                # Appended past the recorder, it still lifts nothing.
                repository.append_event(job_id, "exec_container_removed", forged)
                with self.assertRaises(ValueError):
                    repository.release_leases(job_id)
        # A proof planned before a fence no longer applies after it.
        exec_cessation.mark_unverified(repository, job_id, {"reason": "test"})
        self.assertFalse(exec_cessation.record_proof(repository, job_id, _proof(binding), generation=0))
        self.assertTrue(exec_cessation.record_proof(repository, job_id, _proof(binding), generation=1))
        repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason="supervisor_lost")
        repository.release_leases(job_id)

    def test_a_newer_proof_lifts_the_stop_fence(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        exec_cessation.record_proof(repository, job_id, _proof(binding), generation=0)
        exec_cessation.mark_unverified(repository, job_id, {"reason": "test"})
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)
        self.assertTrue(exec_cessation.record_proof(repository, job_id, _proof(binding), generation=1))
        repository.release_leases(job_id)

    def test_other_jobs_keep_the_permanent_fence(self):
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id = _accepted_job(self.temp, kind="exec")
        self.addCleanup(repository.close)
        repository.transition(job_id, Lifecycle.SUCCEEDED)
        repository.append_event(job_id, "supervisor_stop_uncertain", {})
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_the_lease_reaper_keeps_a_fenced_terminal_jobs_leases(self):
        from sandbox.jobs.models import Lifecycle
        repository, service, job_id = _accepted_job(self.temp, kind="exec")
        self.addCleanup(repository.close)
        repository.transition(job_id, Lifecycle.SUCCEEDED)
        repository.append_event(job_id, "supervisor_stop_uncertain", {})
        service.scheduler.reconcile_stale()
        self.assertEqual(_leases(repository, job_id), 1)

    def test_a_late_settlement_never_fences_an_ended_job(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id = _accepted_job(self.temp)
        self.addCleanup(repository.close)
        repository.transition(job_id, Lifecycle.SUCCEEDED)
        # A reconciler that planned while the job ran arrives late.
        exec_cessation.mark_unverified(repository, job_id, {"reason": "late"})
        self.assertEqual(_fences(repository, job_id), 0)
        self.assertEqual(repository.get(job_id)["lifecycle"], "succeeded")
        repository.release_leases(job_id)

    def test_concurrent_settlements_are_serialized_per_job(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, _binding, _ = self._bound()
        order = []
        with exec_cessation.settling(repository, job_id):
            worker = threading.Thread(target=lambda: (
                exec_cessation.settling(repository, job_id).__enter__(), order.append("second")))
            worker.start()
            time.sleep(0.3)
            order.append("first")
        worker.join(5)
        self.assertEqual(order, ["first", "second"])

    def test_an_already_cancelling_job_records_the_cleanup_reason(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id, _binding, _ = self._bound()
        repository.transition(job_id, Lifecycle.CANCELLING, termination_reason="cancelled_by_request")
        exec_cessation.mark_unverified(repository, job_id, {"reason": "test"})
        row = repository.get(job_id)
        self.assertEqual((row["lifecycle"], row["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"))

    def test_status_of_a_lost_bound_job_is_fast_read_only_and_cancelling(self):
        repository, service, job_id = _accepted_job(self.temp)
        self.addCleanup(repository.close)
        # Recorded the way either release binds, so the old one runs it too.
        repository.append_event(job_id, "exec_container_bound", {
            "container": "sandbox-exec-" + job_id, "binding": NONCE, **DAEMON})
        repository.append_event(job_id, "exec_launch_authorized", {"binding": NONCE})
        _dead_process_identity(repository, job_id, child=True)
        docker = AssertionError("status called Docker")
        with mock.patch("sandbox.core.exec_remove_owned", side_effect=docker, create=True), \
                mock.patch("sandbox.core.exec_owned_containers", side_effect=docker, create=True), \
                mock.patch("sandbox.core.remove_exec_container", side_effect=docker, create=True):
            started = time.monotonic()
            state = service.get(job_id)
            service.reconcile_startup()
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5)
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"), state)
        self.assertEqual(_leases(repository, job_id), 1)
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")

    @unittest.skipUnless(Path("/proc").is_dir(), "needs /proc")
    def test_an_unreaped_supervisor_counts_as_gone_and_a_live_one_does_not(self):
        from sandbox.jobs import exec_cessation
        exited = subprocess.Popen(["true"])
        live = subprocess.Popen(["sleep", "30"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        self.addCleanup(exited.wait)
        end = time.monotonic() + 10
        while time.monotonic() < end and not exec_cessation._process_gone(exited.pid):
            time.sleep(.05)
        self.assertTrue(exec_cessation._process_gone(exited.pid))
        self.assertFalse(exec_cessation._process_gone(live.pid))

    def test_a_launch_never_authorized_recovers_without_docker(self):
        from sandbox.jobs import exec_cessation
        repository, service, job_id, _binding, _ = self._bound()
        _dead_process_identity(repository, job_id)
        service.get(job_id)
        with mock.patch("sandbox.core.exec_remove_owned", side_effect=AssertionError("docker")):
            plan = exec_cessation.recovery(repository, job_id)
            self.assertEqual((plan["status"], plan["authorized"]), ("planned", False), plan)
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan["plan_digest"])
        self.assertEqual(done["status"], "released", done)
        self.assertEqual(done["proof"], "never_authorized")
        self.assertEqual(repository.get(job_id)["lifecycle"], "interrupted")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_background_cleanup_retries_a_failed_docker_check_only_after_its_interval(self):
        from sandbox.jobs import exec_cessation
        repository, service, job_id, binding, _ = self._bound()
        exec_cessation.authorize(repository, job_id, binding)
        _dead_process_identity(repository, job_id, child=True)
        failed = {"removed_verified": False, "removed": [], "detail": "daemon unavailable"}
        with mock.patch("sandbox.core.exec_remove_owned", return_value=failed) as remove, \
                mock.patch.object(exec_cessation, "SETTLE_SECONDS", 0):
            self.assertEqual(exec_cessation.reconcile_into({"interrupted": []}, service),
                             {"interrupted": []})
            exec_cessation.reconcile_active(repository)
            self.assertEqual(remove.call_count, 1)
            remove.return_value = _removed(binding)
            released = exec_cessation.reconcile_active(repository, retry_seconds=0)
        self.assertEqual(released, [job_id])
        self.assertEqual(_leases(repository, job_id), 0)


class SupervisorErrorPathTests(unittest.TestCase):
    """An output-storage failure must not free the lease of a running container."""

    def _fail(self, remover, *, authorized=True, launcher=None):
        from sandbox.jobs import exec_cessation, supervisor
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, _service, job_id = _accepted_job(temp)
        self.addCleanup(repository.close)
        binding, _token = exec_cessation.bind(repository, job_id, DAEMON)
        if authorized:
            exec_cessation.authorize(repository, job_id, binding)
        command = subprocess.Popen(["true"], start_new_session=True)
        command.wait()
        # The launcher scan itself is covered by the real supervisor tests.
        with mock.patch("sandbox.core.exec_remove_owned", side_effect=remover) as removal, \
                mock.patch.object(supervisor, "_normal_exit_unproven", return_value=launcher), \
                mock.patch.object(exec_cessation, "SETTLE_SECONDS", 0):
            released = supervisor._finalize_exec_failure(
                command, {"job_id": job_id, "cancel_grace_seconds": 1}, repository,
                reason="output_storage_failed", completeness="write_failed",
                detail={"error": "OutputError"}, observed_descendants=set(), streams_eof=True)
        return repository, job_id, released, removal

    def test_unproven_removal_fences_instead_of_failing(self):
        repository, job_id, released, _ = self._fail(
            lambda _binding: {"removed_verified": False, "removed": [], "detail": "rm failed"})
        self.assertFalse(released)
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")
        self.assertEqual(_leases(repository, job_id), 1)

    def test_proven_removal_fails_the_job_and_releases(self):
        repository, job_id, released, _ = self._fail(_removed)
        self.assertTrue(released)
        self.assertEqual(repository.get(job_id)["lifecycle"], "failed")

    def test_a_launcher_not_proven_gone_fences_without_asking_docker(self):
        repository, job_id, released, removal = self._fail(
            AssertionError("docker"), launcher="job_environment_running")
        self.assertFalse(released)
        removal.assert_not_called()
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")
        self.assertEqual(_leases(repository, job_id), 1)

    def test_a_launch_never_authorized_needs_no_docker(self):
        repository, job_id, released, removal = self._fail(
            AssertionError("docker"), authorized=False)
        self.assertTrue(released)
        removal.assert_not_called()
        self.assertEqual(repository.get(job_id)["lifecycle"], "failed")


class InstanceLockTests(unittest.TestCase):
    """One WordPress exec job per instance, whatever its workspace label."""

    def test_the_second_workspace_label_queues_on_the_instance_lock(self):
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, service = _real_service(temp, scheduler=True)
        self.addCleanup(repository.close)
        accepted = []
        for workspace in ("one", "two"):
            target = SimpleNamespace(**{**vars(_target(temp)), "workspace_label": workspace})
            dependencies = {"target_service": SimpleNamespace(resolve=lambda _r, t=target: t),
                            "job_service": service}
            out = io.StringIO()
            with mock.patch("sandbox.application.context.durable_job_dependencies",
                            return_value=dependencies), \
                    mock.patch("sandbox.application.context.managed_native_project_selected",
                               return_value=False), \
                    mock.patch("sandbox.config.descriptors.primary_config",
                               return_value=Path(temp) / "sandbox.config.json"), \
                    mock.patch("sandbox.config.descriptors.discover_project_kind", return_value="wordpress"), \
                    mock.patch.object(runtime, "_local_exec_owner", return_value={
                        "instance": "a-qa", "root": temp, "label": "qa"}), \
                    mock.patch.object(runtime, "_in_instance_payload", return_value=(
                        "/bin/sh", "-c", "sleep 4", "--in-instance", "--project-dir", temp,
                        "--label", "qa")), \
                    _docker_on_path(temp, "absent"), mock.patch("sys.stdout", out):
                runtime.cmd_exec({}, _args(project_dir=temp, local=True, detach=True, json=True,
                                           workspace=workspace))
            accepted.append(json.loads(out.getvalue())["job_id"])
        end = time.monotonic() + 20
        while time.monotonic() < end and repository.get(accepted[0])["lifecycle"] != "running":
            time.sleep(.1)
        first, second = (repository.get(job_id) for job_id in accepted)
        self.assertEqual(first["lifecycle"], "running")
        self.assertEqual(second["lifecycle"], "queued")
        self.assertEqual((first["workspace_label"], second["workspace_label"]), ("one", "two"))
        with _docker_on_path(temp, "absent"):
            end = time.monotonic() + 60
            while time.monotonic() < end and service.get(accepted[1])["lifecycle"] not in {
                    "succeeded", "failed"}:
                time.sleep(.2)
        self.assertEqual(service.get(accepted[1])["lifecycle"], "succeeded")

    def test_remote_and_host_local_exec_of_one_staged_instance_share_the_lock(self):
        from sandbox.jobs import exec_cessation
        workspace = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workspace, True)
        remote = {"project_root": workspace, "submission_json": json.dumps(
            {"argv": ["sh", "-lc", f"cd {workspace} && sb exec --local --in-instance -- true"]})}
        local = {"project_root": workspace, "submission_json": json.dumps({"argv": [
            "sb", "exec", "--local", "--in-instance", "--project-dir", workspace,
            "--instance", "x", "--label", "default", "--", "true"]})}
        self.assertEqual(exec_cessation.row_lock_key(remote), exec_cessation.row_lock_key(local))


# Runs inside a real durable job: the in-instance exec path against a
# throwaway Compose project on the real Docker engine.
_DRIVER = r"""
import json, os, sys
sys.path.insert(0, REPO)
from pathlib import Path
from unittest import mock
import sandbox_core as sc
import sandbox.core._docker as docker
import sandbox.commands.runtime as runtime
from sandbox.application.context import runtime_service
from sandbox.runtimes.base import OperationRequest
project, compose_file, home = sys.argv[1:4]
argv = sys.argv[4:]
with mock.patch.object(sc, "sandbox_base", return_value=Path(home)), \
        mock.patch.object(sc, "load_project_config", return_value={"kind": "wordpress", "root": home,
            "wordpressRuntime": {"mode": "compose", "adapter": "compose"}}), \
        mock.patch.object(sc, "registry_get", return_value={"instance": "exec-test"}), \
        mock.patch("sandbox.core._is_herd_instance", return_value=False), \
        mock.patch.object(docker, "_compose_base", return_value=["docker", "compose", "-p", project, "-f", compose_file]), \
        mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None), \
        mock.patch.object(docker, "_require_local_docker_runtime"):
    timeout, exhausted = runtime._durable_exec_budget(None)
    assert not exhausted
    result = runtime_service({}).invoke(OperationRequest(home, "exec", arguments={
        "argv": argv, "timeout": timeout}))
    print(json.dumps({"ok": result.ok, **dict(result.data)}))
"""


def _docker_image(prefix=None):
    if shutil.which("docker") is None:
        return None
    try:
        listed = subprocess.run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    images = [line for line in listed.stdout.splitlines() if line and "<none>" not in line]
    if prefix is not None:
        return next((image for image in sorted(images) if image.startswith(prefix)
                     and image.endswith("-apache")), None)
    for preferred in ("busybox:latest", "alpine:latest"):
        if preferred in images:
            return preferred
    return next((image for image in images if image.startswith("wordpress:")), None)


@unittest.skipUnless(sys.platform.startswith("linux") and _docker_image(), "needs Linux Docker")
class RealDockerDurableExecTests(unittest.TestCase):
    """Durable WordPress exec jobs on the real engine, in a throwaway project."""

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
        self.jobs = []

    def _clean(self):
        names = subprocess.run(["docker", "ps", "-aq", "--filter", f"name={self.tag}"],
                               capture_output=True, text=True, timeout=30).stdout.split()
        names += subprocess.run(["docker", "ps", "-aq", "--filter",
                                 f"label=com.docker.compose.project={self.project}"],
                                capture_output=True, text=True, timeout=30).stdout.split()
        for job in self.jobs:
            names += self._owned(job).split()
            names.append(f"sandbox-exec-{job}")
        if names:
            subprocess.run(["docker", "rm", "-f", *names], capture_output=True, timeout=60)
        subprocess.run(["docker", "compose", "-p", self.project, "-f", str(self.compose_file),
                        "down", "--remove-orphans"], capture_output=True, timeout=120)

    def _listed(self, name, *, running=False):
        return subprocess.run(["docker", "ps", *([] if running else ["-a"]), "--filter",
                               f"name=^/?{name}$", "--format", "{{.Names}}"],
                              capture_output=True, text=True, timeout=30).stdout.strip()

    def _owned(self, job_id, *, running=False):
        """Containers of the job: its label, or its throwaway project's and name."""
        listed = set()
        for selector in (f"label=sandbox.job={job_id}", f"name=sandbox-exec-{job_id}"):
            listed.update(subprocess.run(
                ["docker", "ps", *([] if running else ["-a"]), "-q", "--filter", selector],
                capture_output=True, text=True, timeout=30).stdout.split())
        return " ".join(sorted(listed))

    def _project_containers(self):
        return subprocess.run(["docker", "ps", "-a", "--filter",
                               f"label=com.docker.compose.project={self.project}",
                               "--format", "{{.Names}}"], capture_output=True, text=True,
                              timeout=30).stdout.split()

    def _argv(self, argv):
        return (sys.executable, str(self.driver), self.project, str(self.compose_file), self.temp, *argv)

    def _submit(self, service, argv, deadline, label, *, wrap=None):
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        job_id = service.submit(JobSubmission(
            "wordpress-exec", self.temp, "p", "local", label,
            tuple(wrap or ()) + self._argv(argv), deadline, SourceIdentity("source")))["job_id"]
        self.jobs.append(job_id)
        return job_id

    def _settled(self, service, job_id, wait=120):
        end = time.monotonic() + wait
        while time.monotonic() < end:
            state = service.get(job_id)
            fenced = (state.get("termination_reason") == "exec_container_cleanup_unverified"
                      and not _supervisor_alive(state))
            if fenced or state["lifecycle"] in {"succeeded", "failed", "timed_out", "interrupted"}:
                return state
            time.sleep(.2)
        raise AssertionError(f"job {job_id} did not settle: {state}")

    def _run(self, label, argv=("sleep", "300"), deadline=25, docker=None):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with (_docker_on_path(self.temp, docker) if docker else contextlib.nullcontext()):
            job_id = self._submit(service, argv, deadline, label)
            state = self._settled(service, job_id)
        receipt = json.loads((Path(self.temp) / "jobs" / job_id / "exec-container.json").read_text())
        return repository, service, job_id, state, receipt

    def _crashed(self, label="crash"):
        """A job whose supervisor and launcher were killed while its container runs."""
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id = self._submit(service, ("sleep", "300"), 240, label)
        end = time.monotonic() + 90
        while time.monotonic() < end and not self._owned(job_id, running=True):
            time.sleep(.2)
        self.assertTrue(self._owned(job_id, running=True), "the exec container never started")
        process = repository.snapshot(job_id)["process"]
        os.kill(process["supervisor_pid"], signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(process["supervisor_pid"], 0)
        os.killpg(process["child_pgid"], signal.SIGKILL)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            try:
                os.killpg(process["child_pgid"], 0)
            except ProcessLookupError:
                break
            time.sleep(.1)
        return repository, service, job_id

    def test_timed_out_exec_removes_its_container_and_spares_its_neighbour(self):
        repository, _service, job_id, state, receipt = self._run("normal")
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("timed_out", 124), state)
        self.assertEqual(receipt["outcome"], "deadline_exceeded")
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(self._listed(self.neighbour, running=True), self.neighbour)
        self.assertEqual(_leases(repository, job_id), 0)

    def test_failed_container_removal_keeps_the_lease(self):
        repository, _service, job_id, state, _receipt = self._run("fail-rm", docker="rm-fails")
        self.assertEqual(state["lifecycle"], "cancelling", state)
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertTrue(self._owned(job_id))
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_a_compose_plugin_that_outlives_the_docker_cli_keeps_the_lease(self):
        # The docker CLI is stopped at the deadline while a detached compose
        # process it started is still to create the container.
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        pid_file = Path(self.temp) / "docker-slow-create" / "slow-create.pid"
        self.addCleanup(_kill_quietly, pid_file)
        with _docker_on_path(self.temp, "slow-create"):
            job_id = self._submit(service, ("sleep", "300"), 25, "slow")
            state = self._settled(service, job_id)
        self.assertNotIn(state["lifecycle"], {"succeeded", "failed", "timed_out", "interrupted"},
                         "the job ended while compose could still create its container")
        end = time.monotonic() + 60
        while time.monotonic() < end and not self._project_containers():
            time.sleep(.2)
        self.assertTrue(self._project_containers(), "the delayed create never happened")
        self.assertEqual(_leases(repository, job_id), 1, "the lease was freed before the create")
        from sandbox.jobs import exec_cessation
        # While the detached compose process lives, recovery refuses.
        creator = int(pid_file.read_text().strip())
        end = time.monotonic() + 60
        while time.monotonic() < end and not exec_cessation._process_gone(creator):
            status = exec_cessation.recovery(repository, job_id)["status"]
            if status != "refused":
                # It may exit between the two checks; only then may recovery plan.
                self.assertTrue(exec_cessation._process_gone(creator), status)
            time.sleep(.5)
        plan = exec_cessation.recovery(repository, job_id)
        done = exec_cessation.recovery(repository, job_id, confirm=True,
                                       expected_plan=plan.get("plan_digest"))
        self.assertEqual(done["status"], "released", (plan, done))
        self.assertEqual(self._project_containers(), [])
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_foreign_container_with_the_jobs_name_is_left_alone(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        go = Path(self.temp) / "go"
        job_id = self._submit(service, ("true",), 60, "foreign", wrap=(
            "/bin/sh", "-c", 'while [ ! -e "$0" ]; do sleep 0.1; done; exec "$@"', str(go)))
        foreign = f"sandbox-exec-{job_id}"
        subprocess.run(["docker", "run", "-d", "--name", foreign, "--entrypoint", "sleep",
                        self.image, "600"], check=True, capture_output=True, timeout=120)
        go.touch()
        state = self._settled(service, job_id)
        self.assertEqual(self._listed(foreign, running=True), foreign,
                         "exec removed a container it does not own")
        self.assertIn(state["lifecycle"], {"succeeded", "failed"}, state)
        self.assertEqual(self._owned(job_id).split(), subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"name=^/?{foreign}$"], capture_output=True,
            text=True, timeout=30).stdout.split())
        self.assertEqual(_leases(repository, job_id), 0)

    def test_recovery_on_another_daemon_keeps_the_lease(self):
        repository, _service, job_id = self._crashed("daemon")
        running = self._owned(job_id, running=True)
        self.assertTrue(running)
        from sandbox.jobs import exec_cessation
        # Docker now answers for another daemon with no containers.
        with _docker_on_path(self.temp, "absent"):
            plan = exec_cessation.recovery(repository, job_id)
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan.get("plan_digest"))
        self.assertNotEqual(done.get("status"), "released", (plan, done))
        self.assertEqual(self._owned(job_id, running=True), running)
        self.assertEqual(_leases(repository, job_id), 1)
        plan = exec_cessation.recovery(repository, job_id)
        done = exec_cessation.recovery(repository, job_id, confirm=True,
                                       expected_plan=plan["plan_digest"])
        self.assertEqual(done["status"], "released", done)
        self.assertEqual(self._owned(job_id), "")

    def test_a_killed_supervisor_keeps_the_lease_until_reconcile_proves_the_container_gone(self):
        repository, service, job_id = self._crashed()
        # Status and startup reconciliation stay read-only: the job reports
        # cancelling and keeps its lease while its container runs.
        state = service.get(job_id)
        service.reconcile_startup()
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"), state)
        self.assertEqual(_leases(repository, job_id), 1, "startup reconciliation freed the lease")
        self.assertTrue(self._owned(job_id, running=True))
        from sandbox.jobs import exec_cessation
        plan = exec_cessation.recovery(repository, job_id)
        self.assertEqual((plan["status"], plan["container"]), ("planned", "sandbox-exec-" + job_id), plan)
        done = exec_cessation.recovery(repository, job_id, confirm=True,
                                       expected_plan=plan["plan_digest"])
        self.assertEqual(done["status"], "released", done)
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(repository.get(job_id)["lifecycle"], "interrupted")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_supervisor_crash_before_the_child_identity_is_published_recovers(self):
        from sandbox.application.job_service import JobService
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.scheduler import JobScheduler
        from sandbox.jobs.storage import JobStorage
        launched = []
        repository = JobRepository(Path(self.temp) / "registry.sqlite")
        self.addCleanup(repository.close)
        service = JobService(repository, JobStorage(self.temp, free_disk_reserve=0), None,
                             scheduler=JobScheduler(repository, min_free_disk_mb=0, min_free_memory_mb=0),
                             launcher=lambda path, **_k: launched.append(subprocess.Popen(
                                 [sys.executable, "-c", _CRASH_BEFORE_CHILD.replace("REPO", repr(str(REPO))),
                                  str(path)], cwd=str(REPO), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)))
        job_id = self._submit(service, ("sleep", "300"), 120, "early")
        self.assertEqual(launched[0].wait(timeout=60), -signal.SIGKILL)
        # The child sees its gate close and starts nothing.
        time.sleep(5)
        state = service.get(job_id)
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"), state)
        from sandbox.jobs import exec_cessation
        plan = exec_cessation.recovery(repository, job_id)
        self.assertEqual(plan["status"], "planned", plan)
        done = exec_cessation.recovery(repository, job_id, confirm=True,
                                       expected_plan=plan["plan_digest"])
        self.assertEqual(done["status"], "released", done)
        self.assertEqual(self._project_containers(), [])
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_forged_receipt_does_not_release_a_running_container(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        forger = Path(self.temp) / "forger.py"
        forger.write_text(_FORGER)
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        job_id = service.submit(JobSubmission(
            "wordpress-exec", self.temp, "p", "local", "forged",
            (sys.executable, str(forger), str(repository.path), self.image), 60,
            SourceIdentity("source")))["job_id"]
        self.jobs.append(job_id)
        state = self._settled(service, job_id)
        self.assertEqual(self._owned(job_id, running=True), "",
                         f"a labelled container still runs after the job {state['lifecycle']}")
        if _leases(repository, job_id) == 0:
            self.assertEqual(self._owned(job_id), "")


def _kill_quietly(pid_file):
    with contextlib.suppress(OSError, ValueError):
        os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)


# Runs the real supervisor, killed as it records its child's identity: after
# the binding and the child's launch, before the child is published.
_CRASH_BEFORE_CHILD = r"""
import os, signal, sys
sys.path.insert(0, REPO)
from sandbox.jobs import registry, supervisor
original = registry.JobRepository.put_process_identity
def crash(self, job_id, **fields):
    if fields.get("child_pid") is not None:
        os.kill(os.getpid(), signal.SIGKILL)
    return original(self, job_id, **fields)
registry.JobRepository.put_process_identity = crash
sys.exit(supervisor.run_descriptor(sys.argv[1]))
"""

# A child that starts a container carrying the job's labels itself and then
# claims in its receipt that it removed it.
_FORGER = r"""
import json, os, sqlite3, subprocess, sys
registry, image = sys.argv[1:3]
job = os.environ["SANDBOX_DURABLE_JOB_ID"]
connection = sqlite3.connect("file:" + registry + "?mode=ro", uri=True)
rows = connection.execute("SELECT payload_json FROM job_events WHERE job_id=? AND "
                          "kind='exec_container_bound'", (job,)).fetchall()
nonce = json.loads(rows[-1][0]).get("binding", "") if rows else ""
subprocess.run(["docker", "run", "-d", "--name", "sandbox-exec-" + job, "--label", "sandbox.job=" + job,
                "--label", "sandbox.job.binding=" + nonce, "--entrypoint", "sleep", image, "600"],
               check=True, capture_output=True, timeout=120)
with open(os.environ["SANDBOX_DURABLE_EXEC_RECEIPT"], "w") as handle:
    json.dump({"schema": 1, "container": "sandbox-exec-" + job, "state": "removed",
               "removed_verified": True, "outcome": "completed", "exit_code": 0}, handle)
"""


@unittest.skipUnless(sys.platform.startswith("linux") and _docker_image("wordpress:"),
                     "needs Linux Docker with a wordpress:*-apache image")
class RealDockerWordPressServiceTests(unittest.TestCase):
    """One exec round trip in the generated WordPress `wp` service."""

    def test_exec_sees_the_services_image_bind_mounts_and_user(self):
        import sandbox.core._docker as docker
        image = _docker_image("wordpress:")
        tag = uuid.uuid4().hex[:10]
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        runtime_dir, plugins = Path(temp) / "runtime", Path(temp) / "plugins"
        for folder in (runtime_dir / "wp-exec-parity", runtime_dir / "seeds",
                       runtime_dir / "dl-cache" / "wp-http", runtime_dir / "bin", plugins):
            folder.mkdir(parents=True)
        (runtime_dir / "bin" / "wp-cli.phar").write_text("")
        (runtime_dir / "wp-exec-parity" / "marker.txt").write_text(f"parity-{tag}\n")
        with mock.patch.object(docker, "RUNTIME_DIR", runtime_dir):
            service = docker._web_apache("exec-parity", {"wordpress_image": image,
                                                         "wordpress_port": 18080}, plugins)
        compose_file = Path(temp) / "compose.yml"
        compose_file.write_text("services:\n" + service + f"""  db:
    image: {image}
    command: ["true"]
    healthcheck:
      test: ["CMD", "true"]
""")
        project = f"sandbox-exec-parity-{tag}"
        driver = Path(temp) / "driver.py"
        driver.write_text(_DRIVER.replace("REPO", repr(str(REPO))))
        self.addCleanup(subprocess.run, ["docker", "compose", "-p", project, "-f", str(compose_file),
                                         "down", "--remove-orphans"], capture_output=True, timeout=120)
        repository, jobs = _real_service(temp, scheduler=True)
        self.addCleanup(repository.close)
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        job_id = jobs.submit(JobSubmission(
            "wordpress-exec", temp, "p", "local", "parity",
            (sys.executable, str(driver), project, str(compose_file), temp, "sh", "-c",
             "id -u; cat /var/www/html/marker.txt; test -f /usr/local/etc/php/conf.d/zz-sandbox.ini "
             "&& echo ini-mounted"), 120, SourceIdentity("source")))["job_id"]
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", "sandbox-exec-" + job_id],
                        capture_output=True, timeout=60)
        end = time.monotonic() + 150
        while time.monotonic() < end and jobs.get(job_id)["lifecycle"] not in {
                "succeeded", "failed", "timed_out", "interrupted", "cancelling"}:
            time.sleep(.2)
        state = jobs.get(job_id)
        result = json.loads(jobs.read_output(job_id)["data"].strip().splitlines()[-1])
        configured = subprocess.run(["docker", "image", "inspect", "-f", "{{.Config.User}}", image],
                                    capture_output=True, text=True, timeout=30).stdout.strip()
        self.assertEqual(state["lifecycle"], "succeeded", (state, result))
        uid, marker, ini = result["stdout"].split()
        self.assertEqual(uid, "0" if configured in {"", "root", "0"} else uid)
        self.assertEqual((marker, ini), (f"parity-{tag}", "ini-mounted"))
        self.assertEqual(_leases(repository, job_id), 0)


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

    def test_committed_symlink_through_an_ignored_directory_is_refused(self):
        root = self._repo()
        self._write(root / "real.json")
        (root / ".gitignore").write_text("ignored/\n")
        (root / "ignored").mkdir()
        (root / "sandbox.config.json").symlink_to("ignored/../real.json")
        self._git(root, "add", "real.json", ".gitignore", "sandbox.config.json")
        self._git(root, "commit", "-q", "-m", "link through an ignored directory")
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


class OverlayOrderTests(unittest.TestCase):
    """Sharing the overlay rule with admission keeps the deployer's error order."""

    def test_the_byte_limit_fires_before_a_later_symlink_as_before(self):
        from sandbox.core._remote import snapshot_dirty_overlay
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.bin").write_bytes(b"x" * 200)
            (root / "README").write_text("x\n")
            (root / "b.json").symlink_to("README")
            with self.assertRaisesRegex(ValueError, "exceeds the byte limit"):
                snapshot_dirty_overlay(root, "", ["a.bin", "b.json"], max_bytes=100)


class RemoteWordPressExecProbeTests(unittest.TestCase):
    def _exec(self, probe):
        from sandbox.transports.remote_jobs import RemoteJobTransport
        dependencies = {"target_service": SimpleNamespace(
            resolve=lambda _request: _target("/projects/a", kind="remote", remote="vps"))}
        errors = io.StringIO()
        ssh = mock.Mock(side_effect=probe) if isinstance(probe, BaseException) else mock.Mock(
            return_value=probe)
        with mock.patch("sandbox.application.context.durable_job_dependencies", return_value=dependencies), \
                mock.patch("sandbox.config.descriptors.primary_config",
                           return_value=Path("/projects/a/sandbox.config.json")), \
                mock.patch.object(runtime, "_remote_descriptor_refusal", return_value=None), \
                mock.patch.object(runtime, "_wordpress_exec_selected", return_value=True), \
                mock.patch("sandbox.core._remote.get_remote", return_value={"host": "vps", "provisioned": True}), \
                mock.patch("sandbox.core._remote.remote_sb_path", return_value="/home/u/sandbox/sb-src/sb"), \
                mock.patch("sandbox.core._remote.ssh_run", ssh), \
                mock.patch.object(RemoteJobTransport, "submit", side_effect=RuntimeError("submitted")) as submit, \
                mock.patch("sys.stderr", errors):
            try:
                runtime.cmd_exec({}, _args(remote="vps", detach=True))
            except SystemExit:
                return "refused", errors.getvalue(), ssh, submit
            except RuntimeError as exc:
                return str(exc), errors.getvalue(), ssh, submit
        return "returned", errors.getvalue(), ssh, submit

    def test_an_old_remote_is_refused_before_staging_with_the_migrate_remedy(self):
        outcome, errors, ssh, submit = self._exec(SimpleNamespace(
            returncode=2, stdout="",
            stderr="sandbox: error: unrecognized arguments: --wordpress-exec-contract\n"))
        self.assertEqual(outcome, "refused")
        self.assertIn("sb remote service migrate vps", errors)
        self.assertIn("exec --wordpress-exec-contract", ssh.call_args.args[1])
        submit.assert_not_called()

    def test_an_ssh_failure_is_reported_as_itself_not_as_an_old_remote(self):
        outcome, errors, _ssh, submit = self._exec(SimpleNamespace(
            returncode=255, stdout="", stderr="ssh: connect to host vps port 22: Connection refused"))
        self.assertEqual(outcome, "refused")
        self.assertIn("remote_transport_failed", errors)
        self.assertNotIn("migrate", errors)
        submit.assert_not_called()

    def test_a_probe_timeout_is_a_transport_error_not_a_traceback(self):
        outcome, errors, _ssh, submit = self._exec(subprocess.TimeoutExpired("ssh", 30))
        self.assertEqual(outcome, "refused")
        self.assertIn("remote_transport_failed", errors)
        self.assertNotIn("migrate", errors)
        submit.assert_not_called()

    def test_a_supporting_remote_proceeds_to_submission(self):
        outcome, _errors, _ssh, submit = self._exec(SimpleNamespace(
            returncode=0, stdout=runtime.WORDPRESS_EXEC_CONTRACT + "\n", stderr=""))
        self.assertEqual(outcome, "submitted")
        submit.assert_called_once()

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

    def test_an_unresolved_job_stops_the_poll_and_points_at_job_reconcile(self):
        # A lost supervisor's job reports cancelling with the cleanup reason;
        # the attached caller stops at once instead of polling forever.
        code, _out, err = self._run(as_json=False, state={
            "lifecycle": "cancelling", "termination_reason": "exec_container_cleanup_unverified"})
        self.assertEqual(code, 1)
        self.assertIn("sb job-reconcile --job-id " + "c" * 32, err)


if __name__ == "__main__":
    unittest.main()
