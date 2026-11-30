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
SERVICE = "sandbox-exec-" + JOB
NONCE = "b" * 32
CID = "d" * 64


def _unix_socket(path):
    """A real unix socket file (its inode is what a binding pins)."""
    import socket
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(path))
    sock.close()
    info = os.stat(path)
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"


def _engine(directory):
    path = Path(directory) / "fake-docker.sock"
    if not path.exists():
        _unix_socket(path)
    info = os.stat(path)
    return {"endpoint": "unix://" + str(path), "docker_context": "fake", "socket": str(path),
            "socket_id": f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}", "daemon_id": "FAKE-DAEMON"}


def _removed(_binding, _container=None, **_kwargs):
    return {"removed_verified": True, "removed": [CID], "detail": None}


# The stack's resolved `compose config --format json wp`: Compose has already
# escaped `$` as `$$` in it.
WP_CONFIG = {"name": "sandbox-wp-unit", "services": {"wp": {
    "image": "wordpress:unit", "ports": [{"target": 80, "published": "8080"}],
    "depends_on": {"db": {"condition": "service_healthy"}}, "container_name": "wp",
    "healthcheck": {"test": ["CMD", "true"]}, "restart": "unless-stopped", "profiles": ["web"],
    "environment": {"PRICE": "cost$$5"},
    "volumes": [{"type": "bind", "source": "/srv/cost$$5", "target": "/var/www"},
                {"type": "volume", "source": "wpdata", "target": "/data"}],
    "networks": {"default": {"ipv4_address": "10.0.0.5", "aliases": ["wp"]}}, "user": "33:33"}},
    "networks": {"default": {"name": "sandbox-wp-unit_default", "ipam": {}}},
    "volumes": {"wpdata": {"name": "sandbox-wp-unit_wpdata"}}}


@contextlib.contextmanager
def _wordpress_instance(directory, config=WP_CONFIG, **extra):
    import sandbox_core as sc
    with mock.patch.object(sc, "sandbox_base", return_value=Path(directory)), \
            mock.patch.object(sc, "load_project_config", return_value=WORDPRESS), \
            mock.patch.object(sc, "registry_get", return_value={"instance": "wp-unit"}), \
            mock.patch("sandbox.core._is_herd_instance", return_value=False), \
            mock.patch("sandbox.core._docker._stack_config", return_value=config, create=True), \
            mock.patch("sandbox.core._docker._compose_service_config", return_value=config,
                       create=True):
        # The second name is the stack-config reader of 69700529, patched too
        # so a run against that head exercises its behaviour, not a missing name.
        yield


@contextlib.contextmanager
def _exec_job(directory, job=JOB, kind="wordpress-exec", refusal=None, begin=True,
              may_start=True, lifecycle="running", create_state="unknown"):
    """The environment a wordpress-exec supervisor gives its child, launch authorized."""
    from sandbox.jobs import exec_cessation
    receipt = Path(directory) / "exec-container.json"
    engine = _engine(directory)
    binding = {"binding": NONCE, "token_sha256": "0" * 64, **engine}
    with mock.patch.dict(os.environ, {
            "SANDBOX_DURABLE_JOB_ID": job, "SANDBOX_DURABLE_EXECUTION_KIND": kind,
            "SANDBOX_DURABLE_EXEC_RECEIPT": str(receipt),
            "SANDBOX_DURABLE_EXEC_GATE_FD": "97",
            "SANDBOX_DURABLE_EXEC_REGISTRY": str(Path(directory) / "registry.sqlite"),
            "SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 600)}), \
            mock.patch.object(exec_cessation, "read_gate", return_value="t" * 32), \
            mock.patch.object(exec_cessation, "verify_launch", return_value=(
                (None, refusal) if refusal else (binding, None))), \
            mock.patch.object(exec_cessation, "begin_create", return_value=begin) as began, \
            mock.patch.object(exec_cessation, "record_spawned",
                              # ff037b3's record released Compose through go().
                              side_effect=lambda *_a, go=None, **_k: True if go is None else go()
                              ) as spawned, \
            mock.patch.object(exec_cessation, "record_gate_closed", return_value=True,
                              create=True) as closed, \
            mock.patch.object(exec_cessation, "record_created", return_value=True) as recorded, \
            mock.patch.object(exec_cessation, "may_start", create=True,
                              **({"side_effect": may_start} if callable(may_start)
                                 else {"return_value": may_start})) as starts, \
            mock.patch.object(exec_cessation, "lifecycle", return_value=lifecycle, create=True), \
            mock.patch.object(exec_cessation, "create_state", return_value=create_state,
                              create=True):
        yield SimpleNamespace(receipt=receipt, binding=binding, began=began, spawned=spawned,
                              recorded=recorded, starts=starts, closed=closed)


def _docker_calls(code=0, attached=None, running="false", stdout="child stdout\n",
                  stderr="child stderr\n", truncated=(), started_at="2026-11-30T00:00:00Z"):
    def call(_binding, *args, **_kwargs):
        if args[0] == "start":
            return SimpleNamespace(returncode=code if attached is None else attached,
                                   stdout=stdout, stderr=stderr, termination_reason=None,
                                   **{f"{stream}_truncated": True for stream in truncated})
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout=f"{running} {started_at}\n", stderr="",
                                   termination_reason=None)
        if args[0] == "wait":
            return SimpleNamespace(returncode=0, stdout=f"{code}\n", stderr="", termination_reason=None)
        raise AssertionError(args)
    return call


class WordPressExecTests(unittest.TestCase):
    def _invoke(self, directory, code=0, attached=None, running="false", socket="S", problem=None,
                missing=None, truncated=(), started_at="2026-11-30T00:00:00Z",
                sockets=None, slow_read_back=0.0, timeout=45, stdout="child stdout\n",
                config=WP_CONFIG, created=None, docker_calls=None, **job):
        written = {}

        def compose(_binding, _instance, project, path, *args, **kwargs):
            written.update(project=project, args=args, path=path, kwargs=kwargs,
                           definition=json.loads(Path(path).read_text()))
            if isinstance(created, BaseException):
                raise created
            if kwargs.get("on_spawn") is not None:
                try:
                    written["spawn"] = kwargs["on_spawn"](4321)
                except TypeError:  # ff037b3's hook took the "go" callback too
                    written["spawn"] = kwargs["on_spawn"](4321, lambda: True)
            return created or SimpleNamespace(returncode=0, stdout="", stderr="",
                                              termination_reason=None)

        def round_trip(*_args, **_kwargs):
            time.sleep(slow_read_back)
            return problem
        with _wordpress_instance(directory, config=config), _exec_job(directory, **job) as context, \
                mock.patch("sandbox.core.exec_socket",
                           **({"side_effect": sockets if callable(sockets) else list(sockets)}
                              if sockets is not None
                              else {"return_value": socket})) as sockets_checked, \
                mock.patch("sandbox.core.exec_definition_round_trips", side_effect=round_trip), \
                mock.patch("sandbox.core.exec_prerequisites", return_value=missing,
                           create=True), \
                mock.patch("sandbox.core.exec_remove_owned", side_effect=_removed) as remove, \
                mock.patch("sandbox.core.exec_owned_containers",
                           side_effect=lambda *_a, **_k: [CID] if "spawn" in written else []), \
                mock.patch("sandbox.core.exec_docker",
                           side_effect=docker_calls or _docker_calls(
                               code, attached, running, truncated=truncated,
                               started_at=started_at, stdout=stdout)) as docker, \
                mock.patch("sandbox.core.exec_compose", side_effect=compose) as create:
            service = runtime_service({})
            self.assertIsNone(service.check("/project", "compose.exec"))
            result = service.invoke(OperationRequest("/project", "exec", arguments={
                "argv": ["php", "-r", "echo 'argv with $spaces';"], "timeout": timeout}))
            receipt = json.loads(context.receipt.read_text())
            left = (Path(directory) / "exec-service.json").exists()
        return SimpleNamespace(result=result, remove=remove, docker=docker, create=create,
                               written=written, context=context, receipt=receipt, left=left,
                               sockets=sockets_checked)

    def test_exec_creates_records_then_starts_the_jobs_labelled_container(self):
        for code in (0, 23):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory:
                run = self._invoke(directory, code)
            result = run.result
            self.assertEqual(result.ok, code == 0)
            self.assertEqual(result.project_kind, "wordpress")
            self.assertEqual(result.data["exit_code"], code)
            self.assertEqual(result.data["stdout"], "child stdout\n")
            self.assertEqual(result.data["stderr"], "child stderr\n")
            # Its own Compose project, created only.
            self.assertEqual(run.written["project"], "sandbox-exec-" + JOB)
            self.assertEqual(run.written["args"], ("up", "--no-start", "--no-deps", "exec"))
            # The create is recorded before it is sent, the launcher before
            # Compose runs, the ID before the start.
            run.context.began.assert_called_once()
            self.assertEqual(run.context.began.call_args.kwargs["override"], run.written["path"])
            run.context.spawned.assert_called_once()
            self.assertEqual(run.context.spawned.call_args.args[-1], 4321)
            self.assertTrue(run.written["spawn"])
            self.assertEqual(run.context.recorded.call_args.args[-1], CID)
            self.assertEqual([call.args[1:3] for call in run.docker.call_args_list],
                             [("start", "-a"), ("inspect", "--format"), ("wait", CID)])
            self.assertTrue(all(call.kwargs["socket"] == "S" for call in run.docker.call_args_list))
            run.remove.assert_called_once_with(run.context.binding, CID)
            self.assertTrue(result.data["container_removed"])
            # The generated file held resolved environment; it is gone.
            self.assertFalse(run.left)
            self.assertEqual(run.receipt["output_complete"], True)

    def test_the_one_off_service_is_its_own_project_on_the_stacks_networks(self):
        with tempfile.TemporaryDirectory() as directory:
            definition = self._invoke(directory).written["definition"]
        self.assertEqual(definition["name"], "sandbox-exec-" + JOB)
        service = definition["services"]["exec"]
        self.assertEqual(service["entrypoint"], ["php"])
        # Injected argv is escaped once; values from the resolved config are
        # already escaped and stay as Compose wrote them.
        self.assertEqual(service["command"], ["-r", "echo 'argv with $$spaces';"])
        self.assertEqual(service["environment"], {"PRICE": "cost$$5"})
        self.assertEqual(service["volumes"][0]["source"], "/srv/cost$$5")
        self.assertEqual(service["labels"], {"sandbox.job": JOB, "sandbox.job.binding": NONCE})
        self.assertEqual(service["logging"], {"driver": "json-file",
                                              "options": {"max-size": "1m", "max-file": "1"}})
        self.assertEqual((service["image"], service["user"]), ("wordpress:unit", "33:33"))
        self.assertEqual(service["networks"], {"default": {}})
        self.assertEqual(definition["networks"],
                         {"default": {"external": True, "name": "sandbox-wp-unit_default"}})
        self.assertEqual(definition["volumes"],
                         {"wpdata": {"external": True, "name": "sandbox-wp-unit_wpdata"}})
        for dropped in ("ports", "depends_on", "container_name", "healthcheck", "profiles"):
            self.assertNotIn(dropped, service)
        self.assertEqual((service["restart"], service["pull_policy"]), ("no", "never"))

    def test_an_attach_client_that_exits_with_its_own_status_is_incomplete(self):
        # Both streams ended and Docker reports the container started and
        # exited 0, but the attach client exited 1: its own error, so the
        # output it relayed may be cut short.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, attached=1)
        self.assertFalse(run.result.ok)
        self.assertTrue(run.result.data["output_incomplete"])
        self.assertEqual(run.result.data["reason"]["code"], "exec_output_incomplete")
        self.assertEqual(run.result.data["exit_code"], 0)
        self.assertEqual((run.receipt["attach_exit"], run.receipt["exit_code"],
                          run.receipt["attach_ok"], run.receipt["output_complete"]),
                         (1, 0, False, False))

    def test_a_container_docker_never_started_did_not_run_the_command(self):
        # The attach failed before Docker started the container: StartedAt is
        # zero, and wait would answer the created container's default 0.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, started_at="0001-01-01T00:00:00Z")
        self.assertFalse(run.result.ok)
        self.assertEqual(run.result.data["exit_code"], 125)
        self.assertEqual(run.result.data["reason"]["code"], "exec_not_started")
        self.assertTrue(run.result.data["output_incomplete"])
        self.assertEqual([call.args[1] for call in run.docker.call_args_list], ["start", "inspect"])
        self.assertEqual((run.receipt["started"], run.receipt["exit_code"],
                          run.receipt["output_complete"]), (False, None, False))
        run.remove.assert_called_once_with(run.context.binding, CID)

    def test_an_unanswered_state_inspect_is_unknown_not_never_started(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, running="", started_at="")
        self.assertEqual(run.result.data["reason"]["code"], "exec_attach_failed")
        self.assertEqual(run.result.data["exit_code"], 125)
        self.assertIsNone(run.receipt["started"])

    def test_the_daemon_is_asked_again_before_the_id_is_accepted_and_before_the_start(self):
        # Launch check, then the check before the ID is accepted fails.
        with tempfile.TemporaryDirectory() as directory:
            unattributed = self._invoke(directory, sockets=["S", None])
        unattributed.context.recorded.assert_not_called()
        self.assertEqual(unattributed.docker.call_args_list, [])
        self.assertEqual(unattributed.result.data["reason"]["code"], "exec_create_unconfirmed")
        # The ID is accepted; the check before the start fails.
        with tempfile.TemporaryDirectory() as directory:
            unstarted = self._invoke(directory, sockets=["S", "S", None])
        unstarted.context.recorded.assert_called_once()
        self.assertEqual(unstarted.docker.call_args_list, [])
        self.assertIn("daemon", unstarted.result.data["reason"]["detail"])
        unstarted.remove.assert_called_once_with(unstarted.context.binding, CID)

    def test_preflight_shares_the_commands_budget_with_no_floor(self):
        # The read-back uses the whole 1 s budget: nothing is created, and
        # the job reports a timeout instead of getting a fresh second.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, slow_read_back=1.1)
        run.create.assert_not_called()
        run.context.spawned.assert_not_called()
        self.assertEqual(run.result.data["reason"]["code"], "exec_timed_out")
        self.assertEqual(run.result.data["exit_code"], 124)
        self.assertEqual(run.receipt["outcome"], "deadline_exceeded")

    def test_the_create_gets_the_absolute_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory)
        kwargs = run.written["kwargs"]
        self.assertIsInstance(kwargs["deadline"], float)
        self.assertLessEqual(kwargs["deadline"] - time.monotonic(), 45)
        self.assertNotIn("ready", kwargs)

    def test_output_over_the_results_own_bound_is_reported_capped(self):
        # The runner reported no truncation, but the result's 1 MiB bound
        # clips what is shown: that pass counts too.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, stdout="x" * (1_048_576 + 100))
        self.assertTrue(run.result.data["stdout_truncated"])
        self.assertEqual((run.receipt["output_capped"], run.receipt["output_complete"]),
                         (True, False))

    def test_a_cancel_recorded_before_the_start_starts_nothing(self):
        # job-cancel committed cancelling after the ID was accepted but before
        # its signal landed: the start's own transaction refuses it.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, may_start=False, lifecycle="cancelling")
        run.context.starts.assert_called_once()
        self.assertEqual(run.context.starts.call_args.args[1:], (JOB, NONCE, CID))
        self.assertEqual(run.docker.call_args_list, [])
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_cancelled", 130))
        run.remove.assert_called_once_with(run.context.binding, CID)
        self.assertEqual(run.receipt["outcome"], "cancelled")

    def test_a_cancel_recorded_before_the_spawn_is_a_cancel_not_an_unconfirmed_create(self):
        # The spawn record refused (the job was cancelling): Compose never ran,
        # so nothing is listed, accepted or started.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, create_state="unspawned", lifecycle="cancelling")
        run.context.recorded.assert_not_called()
        self.assertEqual(run.docker.call_args_list, [])
        self.assertEqual(run.result.data["reason"]["code"], "exec_cancelled")
        self.assertNotIn("settlement", run.result.data["stderr"])
        run.remove.assert_not_called()

    def test_a_budget_spent_after_the_id_is_recorded_is_a_timeout_and_removes_it(self):
        # The daemon probe after the ID is accepted uses up the 1 s budget.
        probes = []

        def probe(*_args, **_kwargs):
            probes.append(1)
            if len(probes) == 3:
                time.sleep(1.1)
                return None
            return "S"
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, sockets=probe)
        run.context.recorded.assert_called_once()
        self.assertEqual(run.docker.call_args_list, [])
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_timed_out", 124))
        self.assertEqual(run.receipt["outcome"], "deadline_exceeded")
        run.remove.assert_called_once_with(run.context.binding, CID)

    def test_outcome_probes_share_the_commands_budget(self):
        calls = []
        normal = _docker_calls()

        def docker(binding, *args, **kwargs):
            calls.append((args[0], kwargs.get("timeout")))
            if args[0] != "start" and (kwargs.get("timeout") is None or kwargs["timeout"] <= 0):
                return None  # exec_docker gives no answer once its budget is spent
            if args[0] == "start":
                time.sleep(1.2)  # the command itself runs to the end of the budget
            return normal(binding, *args, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, docker_calls=docker)
        self.assertEqual(calls[0][0], "start")
        self.assertTrue(all(timeout is not None and timeout <= 1 for _name, timeout in calls[1:]),
                        calls)
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_timed_out", 124))
        run.remove.assert_called_once_with(run.context.binding, CID)

    def test_a_budget_spent_while_the_start_is_decided_is_a_timeout(self):
        # may_start waits on SQLite past the 1 s budget: no start is sent, the
        # result is a timeout, and the recorded container is removed.
        def slow(*_args):
            time.sleep(1.1)
            return True
        normal = _docker_calls()

        def docker(binding, *args, **kwargs):
            if kwargs.get("timeout") is not None and kwargs["timeout"] <= 0:
                return None  # exec_docker gives no answer once its budget is spent
            return normal(binding, *args, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, may_start=slow, docker_calls=docker)
        self.assertEqual(run.docker.call_args_list, [])
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_timed_out", 124))
        self.assertEqual(run.receipt["outcome"], "deadline_exceeded")
        run.remove.assert_called_once_with(run.context.binding, CID)

    def test_a_range_refusal_is_a_prelaunch_refusal_not_an_unconfirmed_create(self):
        import sandbox.core as core
        refusal = getattr(core, "ExecLaunchRefused", RuntimeError)(
            "the stack's network range was not prepared: store unavailable")
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, created=refusal)
        data = run.result.data
        self.assertEqual((data["exit_code"], data["reason"]["code"]),
                         (126, "wordpress_exec_launch_refused"))
        self.assertIn("network range", data["reason"]["detail"])
        self.assertNotIn("settlement", data["stderr"])
        run.context.recorded.assert_not_called()
        run.remove.assert_not_called()
        self.assertEqual(run.receipt["state"], "refused")
        self.assertFalse(run.left)

    def test_create_stderr_truncation_is_flagged_from_the_create(self):
        # Nothing started; the shown stderr is the create's, cut at its cap.
        created = SimpleNamespace(returncode=1, stdout="", stderr="create failed\n",
                                  termination_reason=None, stderr_truncated=True)
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, created=created, sockets=["S", None])
        self.assertIn("create failed", run.result.data["stderr"])
        self.assertTrue(run.result.data.get("stderr_truncated"))
        self.assertNotIn("stdout_truncated", run.result.data)

    def test_each_streams_truncation_is_kept_in_the_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, stdout="x" * (1_048_576 + 100))
        self.assertEqual((run.receipt["stdout_truncated"], run.receipt["stderr_truncated"]),
                         (True, False))

    def test_a_service_that_names_other_containers_is_refused_by_shape(self):
        shapes = {"volumes_from": {"volumes_from": ["db:ro"]},
                  "network_mode (service:)": {"network_mode": "service:db"},
                  "network_mode (container:)": {"network_mode": "container:db"}}
        for field, extra in shapes.items():
            config = {**WP_CONFIG, "services": {"wp": {**WP_CONFIG["services"]["wp"], **extra}}}
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                run = self._invoke(directory, config=config)
            self.assertFalse(run.result.ok)
            self.assertEqual(run.result.data["reason"]["code"],
                             "wordpress_exec_unsupported_service_shape")
            self.assertIn(field, run.result.data["reason"]["detail"])
            self.assertIn("run the command through `sb` on a supported service",
                          run.result.data["reason"]["detail"])
            self.assertEqual(run.receipt["outcome"], "refused")
            run.context.began.assert_not_called()
            run.create.assert_not_called()

    def test_capped_output_is_never_complete(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as directory:
                run = self._invoke(directory, code=0, truncated=(stream,))
            # Same codes, a clean attach: the cap alone makes it partial.
            self.assertEqual(run.result.data["exit_code"], 0)
            self.assertTrue(run.result.data[f"{stream}_truncated"])
            self.assertEqual((run.receipt["attach_ok"], run.receipt["output_capped"],
                              run.receipt["output_complete"]), (True, True, False))

    def test_a_stack_that_is_not_up_is_refused_before_any_create_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, missing="the stack's network 'sandbox-wp-unit_default' "
                                                  "does not exist")
        self.assertFalse(run.result.ok)
        self.assertEqual(run.result.data["reason"]["code"], "wordpress_exec_stack_not_up")
        self.assertIn("sb up", run.result.data["stderr"])
        self.assertEqual(run.receipt["outcome"], "refused")
        run.context.began.assert_not_called()
        run.create.assert_not_called()
        run.remove.assert_not_called()

    def test_an_attach_error_is_not_an_argv_that_exits_1(self):
        with tempfile.TemporaryDirectory() as directory:
            own = self._invoke(directory, code=1)
        with tempfile.TemporaryDirectory() as directory:
            broken = self._invoke(directory, code=1, running="true")
        self.assertEqual(own.result.data["exit_code"], 1)
        self.assertNotIn("output_incomplete", own.result.data)
        self.assertTrue(own.receipt["output_complete"])
        # The client returned while the container still ran: its output is lost.
        self.assertEqual(broken.result.data["exit_code"], 125)
        self.assertEqual(broken.result.data["reason"]["code"], "exec_attach_failed")
        self.assertTrue(broken.result.data["output_incomplete"])
        self.assertEqual([call.args[1] for call in broken.docker.call_args_list], ["start", "inspect"])
        broken.remove.assert_called_once()
        self.assertEqual((broken.receipt["attach_ok"], broken.receipt["output_complete"]),
                         (False, False))

    def test_a_definition_that_does_not_round_trip_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, problem="Compose read the exec service's environment "
                                                  "differently than it was written")
        self.assertFalse(run.result.ok)
        self.assertEqual(run.result.data["reason"]["code"], "wordpress_exec_service_unavailable")
        run.create.assert_not_called()
        run.context.spawned.assert_not_called()
        run.remove.assert_not_called()
        self.assertFalse(run.left)

    def test_no_container_starts_outside_a_wordpress_exec_job(self):
        cases = {"direct call": None, "runtime-exec job from an older controller": "runtime-exec"}
        for case, kind in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), contextlib.ExitStack() as stack, \
                    mock.patch("sandbox.core.exec_compose") as compose:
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

    def test_an_unauthorized_or_revoked_launch_or_another_engine_starts_nothing(self):
        cases = {
            "token refused": ({"refusal": "the launch token does not match the job's binding"}, "S"),
            "socket replaced or daemon changed": ({}, None),
            "launch revoked": ({"begin": False}, "S"),
        }
        for case, (options, socket) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), _exec_job(directory, **options) as context, \
                    mock.patch("sandbox.core.exec_socket", return_value=socket), \
                    mock.patch("sandbox.core.exec_prerequisites", return_value=None), \
                    mock.patch("sandbox.core.exec_compose") as compose:
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": ["true"], "timeout": 45}))
                record = json.loads(context.receipt.read_text())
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
                mock.patch("sandbox.core.exec_compose") as compose:
            result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={"argv": ["true"]}))
        self.assertFalse(result.ok)
        compose.assert_not_called()

    def test_no_wrapper_or_process_walk_remains(self):
        import sandbox.application.context as context
        self.assertFalse(hasattr(context, "_EXEC_WRAPPER"))
        self.assertFalse(hasattr(context, "_EXEC_STOP"))
        source = Path(context.__file__).read_text()
        self.assertNotIn("/proc/", source.split("def wordpress_exec", 1)[1].split("def _wordpress_power", 1)[0])


class ExecServiceDefinitionTests(unittest.TestCase):
    """The one-off copy: wp named explicitly; fields naming other containers refused."""

    def _definition(self, config):
        import sandbox.core as core
        import sandbox.core._docker as docker
        with mock.patch.object(docker, "_stack_config", return_value=config), \
                mock.patch.object(docker, "exec_docker", side_effect=AssertionError("no probe")):
            return core.exec_service_definition(
                "wp-unit", {"binding": NONCE}, job_id=JOB, project="sandbox-exec-" + JOB, argv=["true"])

    def _config(self, **service):
        return {**WP_CONFIG, "services": {"wp": {**WP_CONFIG["services"]["wp"], **service}}}

    def test_fields_that_name_other_containers_are_refused_by_name(self):
        import sandbox.core as core
        shapes = {"volumes_from": {"volumes_from": ["db", "data:ro"]},
                  "network_mode (service:)": {"network_mode": "service:db"},
                  "network_mode (container:)": {"network_mode": "container:wp-old"}}
        for field, extra in shapes.items():
            with self.subTest(field=field), self.assertRaises(core.ExecUnsupportedServiceShape) as raised:
                self._definition(self._config(**extra))
            self.assertIn(field, str(raised.exception))
            self.assertIn("run the command through `sb` on a supported service", str(raised.exception))

    def test_other_network_modes_and_plain_services_are_copied_without_docker(self):
        definition = self._definition(self._config(network_mode="none"))
        self.assertEqual(definition["services"]["exec"]["network_mode"], "none")
        self.assertNotIn("networks", definition)
        definition = self._definition(WP_CONFIG)
        self.assertEqual(definition["networks"],
                         {"default": {"external": True, "name": "sandbox-wp-unit_default"}})
        self.assertNotIn("volumes_from", definition["services"]["exec"])

    def test_the_conversion_helpers_are_gone(self):
        import sandbox.core._docker as docker
        for name in ("_volumes_from_mounts", "_stack_container", "_container_inspect",
                     "exec_references_unchanged", "ExecStackNotUp"):
            self.assertFalse(hasattr(docker, name), name)

    def test_the_stack_config_is_read_on_the_recorded_endpoint_unredacted(self):
        import sandbox.core._docker as docker
        runs = []

        class Runner:
            def __init__(self, **kwargs):
                runs.append(kwargs)

            def run(self, argv, **kwargs):
                runs.append({"argv": argv, **kwargs})
                return SimpleNamespace(returncode=0, stdout=json.dumps(WP_CONFIG), stderr="",
                                       termination_reason=None, stdout_truncated=False)
        with mock.patch("sandbox.services.BoundedProcessRunner", Runner), \
                mock.patch.object(docker, "_compose_base", return_value=["docker", "compose"]), \
                mock.patch.object(docker, "_exec_environment", return_value={"DOCKER_HOST": "unix:///x"}):
            config = docker._stack_config("wp-unit", {"endpoint": "unix:///x"}, "wp")
        self.assertEqual(config, WP_CONFIG)
        self.assertIs(runs[0]["redact"], False)
        self.assertEqual(runs[1]["argv"][-4:], ["config", "--format", "json", "wp"])
        self.assertEqual(runs[1]["env"], {"DOCKER_HOST": "unix:///x"})

    def test_prerequisites_name_the_first_missing_network_or_volume(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        definition = {"networks": {"default": {"external": True, "name": "stack_default"}},
                      "volumes": {"wpdata": {"external": True, "name": "stack_wpdata"}}}
        for missing, expected in ((set(), None), ({"stack_default"}, "network 'stack_default'"),
                                  ({"stack_wpdata"}, "volume 'stack_wpdata'")):
            def inspect(_binding, noun, _verb, *args, **_kwargs):
                absent = args[-1] in missing
                return SimpleNamespace(
                    returncode=1 if absent else 0, stdout="", termination_reason=None,
                    stderr=f"Error response from daemon: {noun} {args[-1]} not found" if absent else "")
            with self.subTest(missing=missing), \
                    mock.patch.object(docker, "exec_socket", return_value="S"), \
                    mock.patch.object(docker, "exec_docker", side_effect=inspect):
                problem = core.exec_prerequisites({"binding": NONCE}, definition)
            if expected is None:
                self.assertIsNone(problem)
            else:
                self.assertIn(expected, problem)

    def test_only_dockers_own_absence_answer_means_the_stack_is_not_up(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        definition = {"networks": {"default": {"external": True, "name": "stack_default"}}}
        failed = SimpleNamespace(returncode=1, stdout="", termination_reason=None,
                                 stderr="Cannot connect to the Docker daemon at unix:///x")
        absent = SimpleNamespace(returncode=1, stdout="", termination_reason=None,
                                 stderr="Error response from daemon: network stack_default not found")
        cases = {
            # The CLI failed for another reason: an engine failure.
            "other error": (failed, ["S", "S"]),
            # "not found", but the recorded daemon no longer answers after it.
            "daemon gone after": (absent, ["S", None]),
            # The daemon went away before the probe.
            "daemon gone before": (absent, [None]),
            "no answer": (None, ["S", "S"]),
        }
        for case, (answer, sockets) in cases.items():
            with self.subTest(case=case), \
                    mock.patch.object(docker, "exec_socket", side_effect=sockets), \
                    mock.patch.object(docker, "exec_docker", return_value=answer), \
                    self.assertRaises(core.ExecEngineUnavailable):
                core.exec_prerequisites({"binding": NONCE}, definition)

# Stands in for the docker CLI and engine, keeping containers as folders:
# `compose ... -f exec-service.json config` prints the file back;
# `compose ... -f exec-service.json up --no-start ... exec` creates one from the
# generated service; `start -a ID` runs it in its own session (a container
# outlives its client) and relays its streams; ps, inspect, wait and rm act on
# the folders by ID. Every call's DOCKER_HOST, DOCKER_CONTEXT and
# COMPOSE_REMOVE_ORPHANS are logged. FAKE_DOCKER_CREATE=lost acknowledges a
# create that never lands; =hang creates the container and never returns.
_FAKE_DOCKER = r"""
import json, os, shutil, signal, subprocess, sys, time, uuid
from pathlib import Path
state = Path(os.environ["FAKE_DOCKER_STATE"])
argv = sys.argv[1:]
with open(state.parent / "fake-docker-calls.log", "a") as log:
    log.write(json.dumps([os.environ.get("DOCKER_HOST"), os.environ.get("DOCKER_CONTEXT"),
                          os.environ.get("COMPOSE_REMOVE_ORPHANS"), argv]) + "\n")
def labels(folder):
    return json.loads((folder / "labels.json").read_text())
def gone(container):
    sys.stderr.write("Error: No such container: " + container + "\n")
    sys.exit(1)
def generated():
    path = next(argv[i + 1] for i, item in enumerate(argv) if item == "-f")
    return json.loads(Path(path).read_text())
if argv[:1] == ["compose"] and "config" in argv:
    print(json.dumps(generated()))
elif argv[:1] == ["compose"] and "up" in argv:
    service = generated()["services"]["exec"]
    if os.environ.get("FAKE_DOCKER_CREATE") == "lost":
        sys.exit(0)
    folder = state / (uuid.uuid4().hex * 2)
    folder.mkdir(parents=True)
    (folder / "labels.json").write_text(json.dumps(service["labels"]))
    (folder / "command.json").write_text(json.dumps([*service["entrypoint"], *service["command"]]))
    if os.environ.get("FAKE_DOCKER_CREATE") == "hang":
        time.sleep(300)
elif argv[0] == "context":
    if argv[1] == "show":
        print("fake")
    else:
        print(json.dumps([{"Endpoints": {"docker": {"Host": "unix://" + os.environ["FAKE_DOCKER_SOCKET"],
                                                     "SkipTLSVerify": False}}, "TLSMaterial": {}}]))
elif argv[0] == "info":
    time.sleep(float(os.environ.get("FAKE_DOCKER_INFO_DELAY", "0")))
    print(os.environ.get("FAKE_DOCKER_DAEMON", "FAKE-DAEMON"))
elif argv[0] in ("network", "volume") and argv[1] == "inspect":
    if argv[-1] in os.environ.get("FAKE_DOCKER_MISSING", "").split(","):
        sys.stderr.write("Error response from daemon: " + argv[0] + " " + argv[-1] + " not found\n")
        sys.exit(1)
    print(argv[-1])
elif argv[0] == "ps":
    wanted = [argv[i + 1][len("label="):].split("=", 1) for i, item in enumerate(argv) if item == "--filter"]
    for folder in sorted(state.iterdir()) if state.is_dir() else ():
        if all(labels(folder).get(key) == value for key, value in wanted):
            print(folder.name)
elif argv[0] == "inspect":
    folder = state / argv[-1]
    if not folder.is_dir():
        gone(argv[-1])
    form = argv[argv.index("--format") + 1]
    started = (folder / "pid").exists()
    running = "true" if started and not (folder / "code").exists() else "false"
    if form == "{{.State.Running}}":
        print(running)
    elif form == "{{.State.Running}} {{.State.StartedAt}}":
        print(running, "2026-11-30T00:00:00Z" if started else "0001-01-01T00:00:00Z")
    elif form == "{{.Id}}":
        print(folder.name)
    else:
        print(labels(folder).get(form.split('"')[1], ""))
elif argv[0] == "start" and os.environ.get("FAKE_DOCKER_START") == "attach-fails":
    sys.stderr.write("Error: attach failed\n")
    sys.exit(1)
elif argv[0] == "start":
    folder = state / argv[-1]
    command = [arg.replace("$$", "$") for arg in json.loads((folder / "command.json").read_text())]
    child = subprocess.Popen(["sh", "-c", '"$@"; echo $? > "$CODE.tmp"; mv "$CODE.tmp" "$CODE"', "sh",
                              *command], stdout=open(folder / "out", "wb"),
                             stderr=open(folder / "err", "wb"), start_new_session=True,
                             env={**os.environ, "CODE": str(folder / "code")})
    (folder / "pid").write_text(str(child.pid))
    offsets = {"out": 0, "err": 0}
    while True:
        done = (folder / "code").exists()
        for name, stream in (("out", sys.stdout.buffer), ("err", sys.stderr.buffer)):
            with open(folder / name, "rb") as handle:
                handle.seek(offsets[name])
                chunk = handle.read()
            offsets[name] += len(chunk)
            stream.write(chunk)
            stream.flush()
        if done:
            sys.exit(int((folder / "code").read_text().strip()))
        if os.environ.get("FAKE_DOCKER_START") == "attach-error":
            # The attachment breaks: nothing more is relayed, and the client
            # exits with its own status once the command has finished.
            while not (folder / "code").exists():
                time.sleep(0.05)
            sys.stderr.write("error: attach stream broken\n")
            sys.exit(1)
        time.sleep(0.05)
elif argv[0] == "wait":
    # A created container that never started is "not running": Docker
    # answers at once with its default exit code 0.
    if not (state / argv[1] / "pid").exists():
        print(0)
        sys.exit(0)
    while not (state / argv[1] / "code").exists():
        time.sleep(0.05)
    print((state / argv[1] / "code").read_text().strip())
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
    state.mkdir(exist_ok=True)
    return state, mock.patch.dict(os.environ, {
        "PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_DOCKER_STATE": str(state), "FAKE_DOCKER_SOCKET": _engine(directory)["socket"],
        **environment})


def _kill_fake_containers(state):
    for folder in state.iterdir() if state.is_dir() else ():
        with contextlib.suppress(OSError, ValueError):
            os.killpg(int((folder / "pid").read_text()), signal.SIGKILL)


class WordPressExecContainerTests(unittest.TestCase):
    """Run real children through exec_compose() and the fake docker on PATH."""

    def _exec(self, argv, timeout, on_begin=None, **environment):
        import sandbox.core._docker as docker
        from sandbox.jobs import exec_cessation
        with tempfile.TemporaryDirectory() as directory:
            state, on_path = _fake_docker(directory, **environment)
            self.addCleanup(_kill_fake_containers, state)
            with on_path, _wordpress_instance(directory), _exec_job(directory) as context, \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                if on_begin is not None:
                    context.began.side_effect = on_begin
                # Ambient settings that must not reach an exec call.
                os.environ.update({"DOCKER_CONTEXT": "elsewhere", "COMPOSE_REMOVE_ORPHANS": "1"})
                os.environ.pop("DOCKER_HOST", None)
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": list(argv), "timeout": timeout}))
                record = json.loads(context.receipt.read_text())
                left = sorted(item.name for item in state.iterdir())
                _kill_fake_containers(state)
                log = Path(directory) / "fake-docker-calls.log"
                calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
                self.endpoint = context.binding["endpoint"]
                self.context = context
        self.calls = calls
        del exec_cessation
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
                                  "exit_code": 23, "started": True, "attach_exit": 23,
                                  "attach_ok": True, "output_capped": False,
                                  "output_complete": True, "stdout_truncated": False,
                                  "stderr_truncated": False})
        self.assertEqual(left, [])

    def test_every_docker_call_uses_the_recorded_endpoint_and_nothing_ambient(self):
        self._exec(["true"], timeout=60)
        self.assertTrue(self.calls)
        # The context was resolved to its endpoint at binding time; neither a
        # context nor COMPOSE_REMOVE_ORPHANS reaches any call.
        self.assertEqual({(host, context, orphans) for host, context, orphans, _argv in self.calls},
                         {(self.endpoint, None, None)})
        # Exec Compose calls never read the project's dotenv.
        composed = [argv for *_rest, argv in self.calls if argv[:1] == ["compose"]]
        self.assertTrue(composed)
        self.assertTrue(all(argv[1:3] == ["--env-file", os.devnull] and "-p" in argv
                            for argv in composed), composed)

    def test_timeout_keeps_partial_output_and_removes_the_labelled_container(self):
        result, left, record = self._exec(
            ["sh", "-c", "echo out-before; echo err-before >&2; exec sleep 30"], timeout=2)
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 124)
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertIn("out-before", result.data["stdout"])
        self.assertIn("err-before", result.data["stderr"])
        self.assertEqual(left, [])
        self.assertEqual((record["outcome"], record["exit_code"], record["output_complete"]),
                         ("deadline_exceeded", None, False))

    def test_sigterm_removes_the_container_and_reports_cancelled(self):
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        self.addCleanup(timer.cancel)
        result, left, _ = self._exec(["sleep", "30"], timeout=30)
        self.assertEqual(result.data["reason"]["code"], "exec_cancelled")
        self.assertEqual(result.data["exit_code"], 130)
        self.assertEqual(left, [])

    def test_a_cancel_before_compose_spawns_sends_no_create(self):
        def cancelled_while_recording(*_args, **_kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            return True
        result, left, _ = self._exec(["true"], timeout=30, on_begin=cancelled_while_recording)
        self.assertEqual(result.data["reason"]["code"], "exec_cancelled")
        # Never spawned: settlement counts the create as never issued.
        self.context.spawned.assert_not_called()
        self.assertFalse([argv for *_rest, argv in self.calls if "up" in argv])
        self.assertEqual(left, [])

    def test_a_create_without_an_acknowledged_id_starts_nothing(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_CREATE="lost")
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "exec_create_unconfirmed")
        self.assertNotIn("start", [argv[0] for *_rest, argv in self.calls])
        self.assertEqual(left, [])

    def test_a_create_that_times_out_leaves_its_container_for_settlement(self):
        # The create landed but never answered: the container is the only
        # evidence of it, so the adapter removes nothing.
        result, left, _ = self._exec(["true"], timeout=3, FAKE_DOCKER_CREATE="hang")
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertEqual(len(left), 1)
        self.context.recorded.assert_not_called()
        self.assertNotIn("rm", [argv[0] for *_rest, argv in self.calls])

    def test_an_attach_that_fails_before_the_start_is_not_a_success(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_START="attach-fails")
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 125)
        self.assertEqual(result.data["reason"]["code"], "exec_not_started")
        self.assertNotIn("wait", [argv[0] for *_rest, argv in self.calls])
        self.assertEqual((record["started"], record["output_complete"]), (False, False))
        self.assertEqual(left, [])

    def test_an_attach_error_before_a_clean_exit_is_not_complete_output(self):
        result, left, record = self._exec(["sh", "-c", "sleep 0.5; echo late-output"], timeout=30,
                                          FAKE_DOCKER_START="attach-error")
        self.assertFalse(result.ok)
        self.assertEqual(result.data["exit_code"], 0)
        self.assertTrue(result.data["output_incomplete"])
        self.assertEqual(result.data["reason"]["code"], "exec_output_incomplete")
        self.assertEqual((record["attach_exit"], record["exit_code"], record["output_complete"]),
                         (1, 0, False))
        self.assertEqual(left, [])

    def test_a_stack_without_its_network_is_refused_before_any_create(self):
        result, left, record = self._exec(["true"], timeout=30,
                                          FAKE_DOCKER_MISSING="sandbox-wp-unit_default")
        self.assertEqual(result.data["reason"]["code"], "wordpress_exec_stack_not_up")
        self.assertIn("sb up", result.data["stderr"])
        self.assertEqual(record["outcome"], "refused")
        self.context.began.assert_not_called()
        self.assertFalse([argv for *_rest, argv in self.calls if argv[:1] == ["compose"]])
        self.assertEqual(left, [])

    def test_a_url_fragment_and_a_token_shaped_value_pass_the_read_back(self):
        # Shown output is redacted; the read-back compares the real values.
        token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"
        result, left, record = self._exec(
            ["sh", "-c", 'printf "%s|%s" "$1" "$2"', "sh", "https://example.com/#section", token],
            timeout=60)
        # The values reached the command unchanged; what is shown stays redacted.
        self.assertEqual(result.data["exit_code"], 0, result.data)
        self.assertNotIn(token, result.data["stdout"])
        self.assertTrue(record["output_complete"])
        self.assertEqual(left, [])

    def test_unverified_removal_is_reported_not_ok(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_RM_FAILS="1")
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "exec_container_unverified")
        self.assertIn(f"sb job-reconcile --job-id {JOB}", result.data["stderr"])
        self.assertEqual(len(left), 1)
        # The receipt reports the outcome only; it never claims a removal.
        self.assertNotIn("removed_verified", record)
        self.assertEqual(record["outcome"], "completed")


class ExecGateTests(unittest.TestCase):
    """Compose runs only after "go", written after the spawn record and a fresh check."""

    def _gate(self, on_spawn, *, timeout=30, cancellation=None, deadline=None, probe=None,
              session_error=None, may_go=None, closed=None, gate_lock=None):
        import sandbox.core as core
        import sandbox.core._docker as docker
        writes = []

        class Spy:
            def __getattr__(self, name):
                return getattr(os, name)

            @staticmethod
            def write(descriptor, data):
                writes.append(data)
                return os.write(descriptor, data)
        with tempfile.TemporaryDirectory() as directory:
            _state, on_path = _fake_docker(directory)
            path = Path(directory) / "exec-service.json"
            path.write_text(json.dumps({"name": "p", "services": {"exec": {"image": "x"}}}))
            binding = {**_engine(directory), "binding": NONCE}
            real_socket = docker.exec_socket

            def socket_probe(*args, **kwargs):
                if probe is not None:
                    probe()
                return real_socket(*args, **kwargs)
            sessions = (mock.patch.object(docker, "range_compose_session", side_effect=session_error)
                        if session_error is not None else contextlib.nullcontext())
            with on_path, mock.patch.object(docker, "os", Spy()), \
                    mock.patch.object(docker, "exec_socket", side_effect=socket_probe), \
                    mock.patch.object(docker, "_require_local_docker_runtime"), sessions, \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                try:
                    result = core.exec_compose(
                        binding, "wp-unit", "sandbox-exec-" + JOB, path, "config",
                        timeout=timeout, cancellation=cancellation, on_spawn=on_spawn,
                        **({} if deadline is None else {"deadline": deadline}),
                        **({} if may_go is None else {"may_go": may_go}),
                        **({} if closed is None else {"on_gate_closed": lambda: closed.append(1)}),
                        **({} if gate_lock is None else {"gate_lock": gate_lock}))
                except getattr(core, "ExecLaunchRefused", ()) as exc:
                    result = exc
        return result, writes

    def test_go_follows_the_record(self):
        closed = []
        result, writes = self._gate(lambda _pid: True, closed=closed)
        self.assertEqual((writes, closed), ([b"go\n"], []))
        self.assertEqual(result.returncode, 0)

    def test_a_record_that_finishes_after_the_deadline_starts_nothing(self):
        def slow(_pid):
            time.sleep(1.5)
            return True
        closed = []
        result, writes = self._gate(slow, timeout=1, closed=closed)
        self.assertEqual((writes, closed), ([], [1]))
        self.assertNotEqual(getattr(result, "returncode", 1), 0)

    def test_a_cancel_during_the_record_starts_nothing(self):
        cancellation = SimpleNamespace(state=None)
        cancellation.terminal_status = lambda: cancellation.state

        def cancelled(_pid):
            cancellation.state = "cancelled"
            return True
        closed = []
        _result, writes = self._gate(cancelled, cancellation=cancellation, closed=closed)
        self.assertEqual((writes, closed), ([], [1]))

    def test_a_failed_record_starts_nothing(self):
        # No intent was recorded, so there is no gate to record closed.
        closed = []
        _result, writes = self._gate(lambda _pid: False, closed=closed)
        self.assertEqual((writes, closed), ([], []))

    def test_a_recorded_cancel_after_the_intent_closes_the_gate(self):
        # The job's lifecycle is read outside any transaction, after phase 1.
        closed = []
        _result, writes = self._gate(lambda _pid: True, may_go=lambda: False, closed=closed)
        self.assertEqual((writes, closed), ([], [1]))

    def test_another_daemon_behind_the_same_socket_gets_no_go(self):
        # The socket file stays the same; the daemon answering on it changes
        # while the record is written.
        def switched(_pid):
            os.environ["FAKE_DOCKER_DAEMON"] = "OTHER"
            return True
        closed = []
        with mock.patch.dict(os.environ):
            _result, writes = self._gate(switched, closed=closed)
        self.assertEqual((writes, closed), ([], [1]))

    def test_a_cancel_that_arrives_during_the_second_daemon_probe_gets_no_go(self):
        cancellation = SimpleNamespace(state=None)
        cancellation.terminal_status = lambda: cancellation.state
        probes = []

        def probe():
            probes.append(1)
            if len(probes) == 2:
                # The post-record docker info is running when the cancel lands.
                cancellation.state = "cancelled"
        recorded = []
        _result, writes = self._gate(lambda pid: recorded.append(pid) or True,
                                     cancellation=cancellation, probe=probe)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(len(probes), 2)
        self.assertEqual(writes, [])

    def test_a_slow_daemon_probe_cannot_outlast_a_short_budget(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory:
            _state, on_path = _fake_docker(directory, FAKE_DOCKER_INFO_DELAY="10")
            binding = {**_engine(directory), "binding": NONCE}
            with on_path, mock.patch.object(docker, "_require_local_docker_runtime"):
                started = time.monotonic()
                answered = core.exec_socket(binding, strict=True, deadline=time.monotonic() + 1)
                took = time.monotonic() - started
                spent = core.exec_socket(binding, strict=True, deadline=time.monotonic() - 1)
        self.assertIsNone(answered)
        self.assertLess(took, 5)
        self.assertIsNone(spent)

    def test_the_range_lock_and_allocation_give_up_at_the_deadline(self):
        import fcntl
        from sandbox.remote_network import runtime as range_runtime
        with tempfile.TemporaryDirectory() as home:
            ranges = range_runtime.RangeRuntime(
                Path(home), store=mock.Mock(), overrides=Path(home) / "overrides",
                compose_config=lambda _name: {})
            lock = ranges.override_path("wp-unit").with_suffix(".lock")
            ranges.overrides.mkdir(parents=True)
            holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(holder, fcntl.LOCK_EX)
            try:
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    with ranges.lifecycle("wp-unit", deadline=time.monotonic() + 0.5):
                        pass
                self.assertLess(time.monotonic() - started, 3)
            finally:
                os.close(holder)
            # A spent budget refuses before the store is asked.
            with mock.patch.object(ranges, "active", return_value=True), \
                    mock.patch.object(range_runtime.override, "compose_networks",
                                      return_value=(["default"], [])), \
                    mock.patch.object(range_runtime.override, "docker_names",
                                      return_value={"default": "wp-unit_default"}), \
                    self.assertRaises(range_runtime.RangeError):
                ranges.prepare("wp-unit", deadline=time.monotonic() - 1)
            ranges.store.allocate.assert_not_called()

    def test_a_spent_absolute_deadline_starts_nothing(self):
        recorded = []
        result, writes = self._gate(lambda pid: recorded.append(pid) or True,
                                    deadline=time.monotonic() - 1)
        import sandbox.core as core
        self.assertIsInstance(result, core.ExecLaunchRefused)
        self.assertEqual((writes, recorded), ([], []))

    def test_the_gate_syncs_its_marker_and_directory_before_compose_runs(self):
        # The launcher makes "go" durable before it runs anything: the marker
        # file is synced, then its directory, then argv is executed. A failed
        # sync runs nothing; anything but "go" creates nothing.
        from sandbox.jobs import exec_gate
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "exec-gate-opened")
            calls = []
            real_fsync = os.fsync

            def fsync(descriptor):
                calls.append(("fsync", os.path.basename(os.readlink(f"/proc/self/fd/{descriptor}"))
                              if os.path.exists(f"/proc/self/fd/{descriptor}") else descriptor))
                return real_fsync(descriptor)

            def execvp(path, argv):
                calls.append(("exec", os.path.exists(marker)))
                raise OSError("stop here")

            def feed(data):
                read, write = os.pipe()
                os.write(write, data)
                os.close(write)
                return read
            with mock.patch.object(exec_gate.os, "fsync", side_effect=fsync), \
                    mock.patch.object(exec_gate.os, "execvp", side_effect=execvp), \
                    mock.patch.object(exec_gate.os, "dup2"):
                self.assertEqual(exec_gate.run(marker, ["true"], feed(b"go\n")), exec_gate.REFUSED)
            self.assertEqual([kind for kind, _ in calls], ["fsync", "fsync", "exec"])
            self.assertEqual(calls[-1], ("exec", True))
            if sys.platform.startswith("linux"):
                self.assertEqual([name for _kind, name in calls[:2]],
                                 ["exec-gate-opened", os.path.basename(directory)])
            os.unlink(marker)
            with mock.patch.object(exec_gate.os, "execvp") as executed:
                self.assertEqual(exec_gate.run(marker, ["true"], feed(b"no\n")), exec_gate.REFUSED)
                self.assertEqual(exec_gate.run(marker, ["true"], feed(b"")), exec_gate.REFUSED)
            executed.assert_not_called()
            self.assertFalse(os.path.exists(marker))
            with mock.patch.object(exec_gate.os, "fsync", side_effect=OSError("disk")), \
                    mock.patch.object(exec_gate.os, "execvp") as executed:
                self.assertEqual(exec_gate.run(marker, ["true"], feed(b"go\n")), exec_gate.REFUSED)
            executed.assert_not_called()

    def test_the_real_launcher_runs_argv_only_after_its_marker_exists(self):
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "exec-gate-opened")
            seen = os.path.join(directory, "seen")
            argv = docker._exec_gate_argv(marker, ["/bin/sh", "-c",
                                                   f'test -e "{marker}" && touch "{seen}"'])
            refused = subprocess.run(argv, input=b"stop\n", timeout=30)
            self.assertEqual(refused.returncode, 125)
            self.assertFalse(os.path.exists(marker))
            ran = subprocess.run(argv, input=b"go\n", timeout=30)
            self.assertEqual(ran.returncode, 0)
            self.assertTrue(os.path.exists(seen))

    def test_go_is_decided_under_the_gate_lock_and_the_probe_outside_it(self):
        # The daemon probe runs with the lock free; the last checks and the
        # write run with it held, so job-cancel cannot commit between them.
        import fcntl
        from sandbox.jobs import exec_cessation
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / exec_cessation.GATE_LOCK_NAME
            held = []

            def lock_is_held():
                descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return False
                except BlockingIOError:
                    return True
                finally:
                    os.close(descriptor)

            def may_go():
                held.append(("may_go", lock_is_held()))
                return True
            probes = []
            _result, writes = self._gate(
                lambda _pid: True, may_go=may_go, probe=lambda: probes.append(lock_is_held()),
                gate_lock=lambda: exec_cessation.gate_lock(lock))
        self.assertEqual(writes, [b"go\n"])
        self.assertEqual(held, [("may_go", True)])
        self.assertEqual(probes, [False, False])

    def test_a_held_gate_lock_closes_the_gate(self):
        # Job-cancel is committing (it holds the lock) past the wait: no "go".
        from sandbox.jobs import exec_cessation
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / exec_cessation.GATE_LOCK_NAME
            closed = []
            with exec_cessation.gate_lock(lock):
                _result, writes = self._gate(
                    lambda _pid: True, closed=closed,
                    gate_lock=lambda: exec_cessation.gate_lock(lock, timeout=0))
        self.assertEqual((writes, closed), ([], [1]))

    def test_a_slow_probe_between_the_phases_holds_no_lock(self):
        # Three launches sit in their post-intent daemon probe at once; a
        # cancel of an unrelated job still commits within its own timeout.
        import sandbox.core as core
        import sandbox.core._docker as docker
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
        from sandbox.jobs.registry import JobRepository
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, service, first = _accepted_job(temp, label="l0")
        self.addCleanup(repository.close)
        jobs = [first]
        for index in range(1, 4):
            job_id = service.submit(JobSubmission(
                "wordpress-exec", f"{temp}/p{index}", f"p{index}", "local", f"l{index}", ("true",),
                60, SourceIdentity("s")))["job_id"]
            repository.transition(job_id, Lifecycle.RUNNING)
            jobs.append(job_id)
        launches, unrelated = jobs[:3], jobs[3]
        nonces = {}
        for job_id in jobs:
            binding, _ = exec_cessation.bind(repository, job_id, _daemon(temp))
            nonces[job_id] = binding["binding"]
        for job_id in launches:
            exec_cessation.begin_create(repository.path, job_id, nonces[job_id])
        canceller = JobRepository(repository.path, busy_timeout_ms=1000)
        self.addCleanup(canceller.close)
        probing = threading.Semaphore(0)
        done = threading.Event()
        local = threading.local()
        results, errors = {}, []

        def probe(binding, *_args, **_kwargs):
            local.calls = getattr(local, "calls", 0) + 1
            if local.calls == 2:  # the probe after the intent
                probing.release()
                done.wait(15)
            return binding.get("socket_id")
        with tempfile.TemporaryDirectory() as directory:
            _fake, on_path = _fake_docker(directory)
            path = Path(directory) / "exec-service.json"
            path.write_text(json.dumps({"name": "p", "services": {"exec": {"image": "x"}}}))
            engine = {**_engine(directory), "binding": NONCE}

            def launch(job_id):
                def on_spawn(pid, go=None):
                    return exec_cessation.record_spawned(
                        repository.path, job_id, nonces[job_id], pid,
                        **({} if go is None else {"go": go}))
                try:
                    results[job_id] = core.exec_compose(
                        engine, "wp-unit", "sandbox-exec-" + job_id, path, "config", timeout=30,
                        on_spawn=on_spawn)
                except Exception as exc:  # noqa: BLE001 - reported below
                    errors.append(exc)
            with on_path, mock.patch.object(docker, "exec_socket", side_effect=probe), \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                threads = [threading.Thread(target=launch, args=(job_id,)) for job_id in launches]
                for thread in threads:
                    thread.start()
                try:
                    self.assertTrue(probing.acquire(timeout=15), "no launch reached its probe")
                    started = time.monotonic()
                    try:
                        canceller.transition(unrelated, Lifecycle.CANCELLING)
                        cancel = "committed"
                    except Exception as exc:  # noqa: BLE001
                        cancel = str(exc)
                    took = time.monotonic() - started
                    concurrent = 1 + sum(probing.acquire(timeout=5) for _ in range(2))
                finally:
                    done.set()
                    for thread in threads:
                        thread.join(60)
        self.assertEqual(cancel, "committed")
        self.assertLess(took, 1.5)
        self.assertEqual(concurrent, 3)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(result.returncode for result in results.values()), [0, 0, 0])

    def test_a_range_prepare_refusal_raises_with_its_reason(self):
        import sandbox.core as core
        recorded = []
        result, writes = self._gate(lambda pid: recorded.append(pid) or True,
                                    session_error=RuntimeError("range store unavailable"))
        self.assertIsInstance(result, getattr(core, "ExecLaunchRefused", type(None)))
        self.assertIn("range store unavailable", str(result))
        self.assertEqual((writes, recorded), ([], []))

    def test_every_bounding_pass_reports_truncation(self):
        from sandbox.services import BoundedProcessRunner
        cases = {
            # 40 raw bytes fit the 64-byte bound; decoded, each becomes a
            # 3-byte replacement character and the text is clipped.
            "utf-8 replacement": (BoundedProcessRunner(max_output=64),
                                  [sys.executable, "-c",
                                   "import sys; sys.stdout.buffer.write(bytes([255]) * 40)"]),
            # 30 bytes fit; each secret becomes the redaction marker and the
            # redacted text is clipped.
            "redaction": (BoundedProcessRunner(max_output=64, secret_values=("q",)),
                          ["printf", "%s", "q" * 30]),
        }
        for case, (runner, argv) in cases.items():
            with self.subTest(case=case):
                result = runner.run(argv, start_new_session=False)
                self.assertLessEqual(len(result.stdout.encode()), 64)
                self.assertTrue(result.stdout_truncated, result)
        untouched = BoundedProcessRunner(max_output=64).run(["printf", "%s", "fits"],
                                                           start_new_session=False)
        self.assertFalse(untouched.stdout_truncated)

    def test_private_output_is_parsed_unredacted_and_shown_output_is_redacted(self):
        from sandbox.services import BoundedProcessRunner
        token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"
        argv = ["printf", "%s %s", "https://example.com/#section", token]
        private = BoundedProcessRunner(redact=False).run(argv, start_new_session=False)
        shown = BoundedProcessRunner().run(argv, start_new_session=False)
        self.assertEqual(private.stdout, f"https://example.com/#section {token}")
        self.assertNotIn(token, shown.stdout)


class ExecEngineTests(unittest.TestCase):
    """WordPress exec runs only on a local unix-socket engine, pinned to its daemon."""

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)

    def _identity(self, **environment):
        import sandbox.core as core
        import sandbox.core._docker as docker
        _state, on_path = _fake_docker(self.temp, **environment)
        with on_path, mock.patch.object(docker, "_require_local_docker_runtime"):
            for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
                if key not in environment:
                    os.environ.pop(key, None)
            return core.exec_daemon_identity()

    def test_a_unix_socket_context_is_resolved_to_its_endpoint_once(self):
        engine = self._identity()
        expected = _engine(self.temp)
        self.assertEqual({key: engine[key] for key in ("endpoint", "docker_context", "daemon_id",
                                                       "socket", "socket_id")},
                         {key: expected[key] for key in ("endpoint", "docker_context", "daemon_id",
                                                         "socket", "socket_id")})

    def test_tcp_ssh_and_tls_engines_are_refused(self):
        import sandbox.core as core
        for environment in ({"DOCKER_HOST": "tcp://127.0.0.1:2376"},
                            {"DOCKER_HOST": "ssh://user@host"},
                            {"DOCKER_HOST": "unix://" + _engine(self.temp)["socket"],
                             "DOCKER_TLS_VERIFY": "1"}):
            with self.subTest(environment=environment), self.assertRaises(core.ExecDaemonUnsupported):
                self._identity(**environment)

    def test_a_replaced_socket_is_refused_for_launch_and_accepted_on_the_same_daemon(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        engine = {**_engine(self.temp), "binding": NONCE}
        _state, on_path = _fake_docker(self.temp)
        with on_path, mock.patch.object(docker, "_require_local_docker_runtime"):
            old = core.exec_socket(engine, strict=True)
            self.assertEqual(old, engine["socket_id"])
            os.unlink(engine["socket"])
            # A restarted engine's socket; Linux may hand it the same inode
            # number, and file times tick coarsely.
            time.sleep(0.05)
            _unix_socket(engine["socket"])
            # A call pinned to the old socket is not made.
            self.assertIsNone(core.exec_docker(engine, "info", socket=old))
            # A launch needs the recorded socket.
            self.assertIsNone(core.exec_socket(engine, strict=True))
            # A proof accepts the new socket when the same daemon answers on it.
            self.assertEqual(core.exec_owned_containers(engine), [])
            self.assertTrue(core.exec_label_clear(engine)["removed_verified"])
        _state, on_path = _fake_docker(self.temp, FAKE_DOCKER_DAEMON="OTHER")
        with on_path, mock.patch.object(docker, "_require_local_docker_runtime"):
            # Another daemon on that socket proves nothing.
            self.assertIsNone(core.exec_owned_containers(engine))
            self.assertFalse(core.exec_label_clear(engine)["removed_verified"])

    def test_removal_takes_only_the_recorded_id_and_reports_any_other(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        engine = {**_engine(self.temp), "binding": NONCE}
        state, on_path = _fake_docker(self.temp)
        for name in ("1" * 64, "2" * 64):
            (state / name).mkdir()
            (state / name / "labels.json").write_text(json.dumps(
                {"sandbox.job": JOB, "sandbox.job.binding": NONCE}))
        with on_path, mock.patch.object(docker, "_require_local_docker_runtime"):
            # No recorded ID: nothing is removed, and the label is not clear.
            self.assertFalse(core.exec_remove_owned(engine, None)["removed_verified"])
            cleared = core.exec_label_clear(engine)
            self.assertEqual(sorted(cleared["unaccounted"]), ["1" * 64, "2" * 64])
            self.assertEqual(len(list(state.iterdir())), 2)
            # The recorded ID goes; the other stays, and the proof fails.
            result = core.exec_remove_owned(engine, "1" * 64)
            self.assertEqual(result["removed"], ["1" * 64])
            self.assertFalse(result["removed_verified"])
            self.assertIn("2" * 12, result["detail"])
            self.assertEqual([item.name for item in state.iterdir()], ["2" * 64])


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


def _fake_engine_body(socket, *, tls=False):
    context = json.dumps([{"Endpoints": {"docker": {"Host": "unix://" + str(socket), "SkipTLSVerify": False}},
                           "TLSMaterial": {"docker": ["ca.pem"]} if tls else {}}])
    return ('case "$1" in context) if [ "$2" = show ]; then echo fake; '
            f"else echo '{context}'; fi; exit 0;; info) echo FAKE-DAEMON; exit 0;; esac\n")


def _docker_on_path(directory, mode):
    """A ``docker`` first on PATH. The fake engine modes answer for one unix
    socket: ``absent`` finds no container; ``ps-fails`` cannot list;
    ``present`` lists a container whose label it cannot match; ``tls`` is a
    TLS context; ``broken`` fails everything. ``rm-fails`` refuses only
    ``rm`` and passes the rest to the real CLI; ``slow-create`` starts the
    exec create (``compose run`` or ``compose up``, with a copy of its generated
    file) in a detached session after ``SLOW_CREATE_DELAY`` (20) seconds,
    recording its PID in ``slow-create.pid``, while the CLI it replaces never
    returns; ``start-fails`` fails ``docker start`` as an attach error before
    the start does, passing the rest to the real CLI; ``late-group`` does the same without leaving the job's process
    group, as a Compose plugin that outlives the docker CLI does;
    ``delayed`` acknowledges the
    create and makes its container appear 8 s later from a process that
    carries none of the job's environment, as a slow engine would."""
    real = shutil.which("docker") or "/usr/bin/docker"
    folder = Path(directory) / f"docker-{mode}"
    folder.mkdir(exist_ok=True)
    socket = folder / "e.sock"
    if not socket.exists():
        _unix_socket(socket)
    engine = _fake_engine_body(socket)
    bodies = {
        "absent": engine + ('case "$1" in inspect) echo "Error: No such container: x" >&2; exit 1;; '
                            'rm) exit 1;; esac\nexit 0\n'),
        "ps-fails": engine + ('case "$1" in inspect) echo "Error: No such container: x" >&2; exit 1;; '
                              'esac\necho "cannot list" >&2\nexit 1\n'),
        "present": engine + 'case "$1" in ps) echo deadbeef;; inspect) echo another;; esac\nexit 0\n',
        "tls": _fake_engine_body(socket, tls=True) + "exit 0\n",
        "broken": 'echo "docker is unavailable" >&2\nexit 1\n',
        "rm-fails": f'if [ "$1" = rm ]; then echo "simulated rm -f failure" >&2; exit 1; fi\nexec {real} "$@"\n',
        "slow-create": (
            'case " $* " in *" compose "*" run "*|*" compose "*" up "*)\n'
            f'  exec {sys.executable} {folder}/slow.py "$@";;\nesac\n'
            f'exec {real} "$@"\n'),
        "delayed": (
            'case " $* " in *" compose "*" run "*|*" compose "*" up "*)\n'
            f'  exec {sys.executable} {folder}/delayed.py "$@";;\nesac\n'
            f'exec {real} "$@"\n'),
        "start-fails": ('if [ "$1" = start ]; then echo "Error: attach failed" >&2; exit 1; fi\n'
                        f'exec {real} "$@"\n'),
    }
    bodies["late-group"] = bodies["slow-create"]
    if mode == "delayed":
        (folder / "delayed.py").write_text(_DELAYED_CREATE.replace("REAL", repr(real)))
    if mode in ("slow-create", "late-group"):
        slow = _SLOW_CREATE.replace("REAL", repr(real)).replace("FOLDER", repr(str(folder)))
        if mode == "late-group":
            slow = slow.replace('["setsid", "sh"', '["sh"')
        (folder / "slow.py").write_text(slow)
    script = folder / "docker"
    script.write_text("#!/bin/sh\n" + bodies[mode])
    script.chmod(0o755)
    return _on_path(folder, fake=mode not in {"rm-fails", "slow-create", "late-group", "delayed",
                                             "start-fails"})


@contextlib.contextmanager
def _on_path(folder, *, fake):
    """PATH starts at ``folder``; a fake engine is selected by its context alone."""
    with mock.patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"}):
        if fake:
            os.environ.pop("DOCKER_HOST", None)
            os.environ.pop("DOCKER_CONTEXT", None)
        yield


# The `slow-create` shim: Compose reads its file at once, so the copy stands
# in for the file the job deletes once its create call returns.
_SLOW_CREATE = r"""
import os, shutil, subprocess, sys, time
real, folder, argv = REAL, FOLDER, sys.argv[1:]
for index, item in enumerate(argv[:-1]):
    if item == "-f" and argv[index + 1].endswith("exec-service.json"):
        copy = os.path.join(folder, "exec-service-copy.json")
        shutil.copy(argv[index + 1], copy)
        argv[index + 1] = copy
delay = os.environ.get("SLOW_CREATE_DELAY", "20")
child = subprocess.Popen(["setsid", "sh", "-c", 'sleep ' + delay + '; exec "$0" "$@"', real, *argv],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(os.path.join(folder, "slow-create.pid"), "w") as handle:
    handle.write(str(child.pid))
time.sleep(300)
"""


# The `delayed` shim: acknowledges the create at once and exits; a process
# with an empty environment (no job ID, outside every scan) creates the
# labelled container 8 s later. Works for `compose run --label ...` and for
# `compose up` of a generated exec-service.json.
_DELAYED_CREATE = r"""
import json, os, subprocess, sys
real, argv = REAL, sys.argv[1:]
labels = {}
for index, item in enumerate(argv):
    if item in ("--label", "-l"):
        key, value = argv[index + 1].split("=", 1)
        labels[key] = value
    if item == "-f" and argv[index + 1].endswith("exec-service.json"):
        service = next(iter(json.load(open(argv[index + 1]))["services"].values()))
        labels.update(service["labels"])
    if item == "-p":
        labels["com.docker.compose.project"] = argv[index + 1]
image = os.environ["DELAYED_IMAGE"]
flags = " ".join("--label " + json.dumps(k + "=" + v) for k, v in labels.items())
subprocess.Popen(["setsid", "env", "-i", "PATH=/usr/bin:/bin", "sh", "-c",
                  f"sleep 8; exec {real} run -d {flags} --entrypoint sleep {image} 300"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print("f" * 64)
"""


def _container_receipt(record, exit_code):
    body = json.dumps({"schema": 1, **record}).replace("CONTAINER", "sandbox-exec-$SANDBOX_DURABLE_JOB_ID")
    return ("/bin/sh", "-c", f"printf '%s' \"{body.replace(chr(34), chr(92) + chr(34))}\" > "
            f'"$SANDBOX_DURABLE_EXEC_RECEIPT"; exit {exit_code}')


# A child that records its create the way the adapter does, then exits:
# `unspawned` records only that the create was sent, `spawned` also that
# Compose was started, `created` also an acknowledged ID; `forged` is
# `created` with a receipt that claims the container was removed; `unopened`
# records its intent with a marker path it never creates.
_CREATING_CHILD = r"""
import json, os, sys
sys.path.insert(0, REPO)
from sandbox.jobs import exec_cessation
from sandbox.jobs.registry import JobRepository
registry, job = os.environ["SANDBOX_DURABLE_EXEC_REGISTRY"], os.environ["SANDBOX_DURABLE_JOB_ID"]
repository = JobRepository.open_existing(registry, read_only=True)
nonce = exec_cessation.binding(repository, job)["binding"]
repository.close()
assert exec_cessation.begin_create(registry, job, nonce)
if sys.argv[1] in ("spawned", "created", "forged"):
    assert exec_cessation.record_spawned(registry, job, nonce, os.getpid())
if sys.argv[1] == "unopened":
    marker = os.path.join(os.path.dirname(os.environ["SANDBOX_DURABLE_EXEC_RECEIPT"]),
                          exec_cessation.GATE_MARKER_NAME)
    assert exec_cessation.record_spawned(registry, job, nonce, os.getpid(), gate_marker=marker)
if sys.argv[1] in ("created", "forged"):
    assert exec_cessation.record_created(registry, job, nonce, "f" * 64)
forged = {"state": "removed", "removed_verified": True} if sys.argv[1] == "forged" else {}
exec_cessation.write_receipt(os.environ["SANDBOX_DURABLE_EXEC_RECEIPT"],
                             {"state": "finished", "outcome": "completed", "exit_code": 0,
                              "output_complete": sys.argv[1] != "unspawned", **forged})
"""


def _events(repository, job_id, kind):
    with repository.transaction() as connection:
        return [json.loads(row[0]) for row in connection.execute(
            "SELECT payload_json FROM job_events WHERE job_id=? AND kind=? ORDER BY sequence",
            (job_id, kind)).fetchall()]


def _event_trail(repository, job_id):
    """Every event of one job, in order, for assertion messages."""
    with repository.transaction() as connection:
        return "\n".join(f"{kind} {payload}" for kind, payload in connection.execute(
            "SELECT kind, payload_json FROM job_events WHERE job_id=? ORDER BY sequence", (job_id,)))


def _raw_event(repository, job_id, kind, payload):
    """Insert an event past every writer's checks, as a corrupt or forged record would."""
    with repository.transaction(immediate=True) as connection:
        sequence = connection.execute("SELECT COALESCE(MAX(sequence), -1) + 1 FROM job_events "
                                      "WHERE job_id=?", (job_id,)).fetchone()[0]
        connection.execute("INSERT INTO job_events(job_id, sequence, kind, occurred_at, payload_json) "
                           "VALUES(?,?,?,?,?)", (job_id, sequence, kind, "2026-01-01T00:00:00Z",
                                                 json.dumps(payload)))


class ExecHandoffSupervisorTests(unittest.TestCase):
    """The real supervisor, with a shell or a small script standing in for the exec child."""

    PRINT_ENV = ('printf "%s|%s|%s|%s" "${SANDBOX_DURABLE_DEADLINE_AT:-}" '
                 '"${SANDBOX_DURABLE_EXEC_RECEIPT:-}" "${SANDBOX_DURABLE_EXEC_GATE_FD:-}" '
                 '"${SANDBOX_DURABLE_EXEC_REGISTRY:-}"')

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.child = Path(self.temp) / "child.py"
        self.child.write_text(_CREATING_CHILD.replace("REPO", repr(str(REPO))))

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

    def _job(self, argv, docker="absent", label=None):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, docker):
            job_id, state = _submit_and_wait(service, self.temp, "wordpress-exec", argv, 40,
                                             label=label or "w" + uuid.uuid4().hex[:8])
        return repository, job_id, state

    def _receipt_job(self, record, exit_code, docker="absent"):
        return self._job(_container_receipt(record, exit_code), docker)

    def _creating_job(self, mode, docker="absent"):
        return self._job((sys.executable, str(self.child), mode), docker)

    def test_a_launch_that_never_sent_its_create_is_sealed_and_proven(self):
        repository, job_id, state = self._receipt_job({"outcome": "completed", "exit_code": 0}, 0)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        (bound,) = _events(repository, job_id, "exec_container_bound")
        # The context was resolved once, to its literal endpoint.
        self.assertEqual((bound["docker_context"], bound["daemon_id"]), ("fake", "FAKE-DAEMON"))
        self.assertTrue(bound["socket"].endswith("e.sock"))
        self.assertEqual(bound["endpoint"], "unix://" + bound["socket"])
        self.assertRegex(bound["binding"], "^[0-9a-f]{32}$")
        self.assertRegex(bound["token_sha256"], "^[0-9a-f]{64}$")
        self.assertNotIn("token", bound)
        (authorized,) = _events(repository, job_id, "exec_launch_authorized")
        (revoked,) = _events(repository, job_id, "exec_launch_revoked")
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual({authorized["binding"], revoked["binding"], proof["binding"]}, {bound["binding"]})
        self.assertEqual(proof["source"], "create_never_sent")

    def test_a_recorded_container_is_proven_gone_by_its_id(self):
        repository, job_id, state = self._creating_job("created")
        self.assertEqual(state["lifecycle"], "succeeded", state)
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual((proof["source"], proof["container_id"]), ("docker", "f" * 64))

    def test_a_create_sent_but_never_spawned_is_proven_never_issued(self):
        repository, job_id, state = self._creating_job("unspawned")
        self.assertEqual(state["lifecycle"], "succeeded", state)
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual(proof["source"], "create_never_issued")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_each_streams_truncation_reaches_the_durable_result(self):
        _repository, _job_id, state = self._receipt_job(
            {"state": "finished", "outcome": "completed", "exit_code": 0, "output_complete": False,
             "stdout_truncated": True, "stderr_truncated": False}, 0)
        result = json.loads(state["result_json"])
        self.assertEqual((result.get("stdout_truncated"), result.get("stderr_truncated")),
                         (True, False), state)
        self.assertEqual(state["output_completeness"], "partial")

    def test_the_receipt_carries_incomplete_output_into_the_job_status(self):
        _repository, _job_id, state = self._creating_job("unspawned")
        self.assertEqual(state["output_completeness"], "partial", state)
        _repository, _job_id, state = self._creating_job("created")
        self.assertEqual(state["output_completeness"], "complete", state)

    def test_a_create_whose_outcome_is_unknown_keeps_the_fence(self):
        # Its intent recorded no marker, so Compose may have run: Docker
        # listing nothing proves nothing.
        repository, job_id, state = self._creating_job("spawned")
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"), state)
        self.assertIn("outcome is unknown", json.loads(state["result_json"])["reason"])
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))

    def test_an_unopened_gate_releases_once_its_launcher_is_gone(self):
        # The child, its launcher and their group are gone (the supervisor
        # stopped them) and the launcher never created its marker.
        repository, job_id, state = self._creating_job("unopened")
        self.assertEqual(state["lifecycle"], "succeeded", state)
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual(proof["source"], "gate_unopened")
        self.assertEqual(proof["evidence"], {"child_gone": True, "launcher_gone": True,
                                             "launcher_group_gone": True, "gate_opened": False})
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_deadline_stop_is_timed_out_but_an_argv_exit_124_is_failed(self):
        _, _, stopped = self._receipt_job({"outcome": "deadline_exceeded", "exit_code": 124}, 124)
        repository, job_id, own = self._receipt_job({"outcome": "completed", "exit_code": 124}, 124)
        self.assertEqual((stopped["lifecycle"], stopped["exit_code"]), ("timed_out", 124))
        self.assertEqual((own["lifecycle"], own["exit_code"]), ("failed", 124))
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_forged_receipt_is_not_a_proof(self):
        # The child recorded a container and claims it is gone; Docker shows
        # that ID with a label that is not the job's, so nothing is proven.
        repository, job_id, state = self._creating_job("forged", docker="present")
        self.assertEqual(state["lifecycle"], "cancelling", state)
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_a_recorded_container_keeps_the_lease_when_docker_cannot_answer(self):
        repository, job_id, state = self._creating_job("created", docker="ps-fails")
        self.assertEqual(state["lifecycle"], "cancelling")
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_an_engine_that_cannot_be_identified_fails_before_launch(self):
        marker = Path(self.temp) / "ran"
        repository, job_id, state = self._job(("touch", str(marker)), docker="broken")
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("failed", "exec_daemon_unavailable"))
        self.assertFalse(marker.exists())
        self.assertEqual(_events(repository, job_id, "exec_container_bound"), [])
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_tls_engine_is_refused_before_launch(self):
        marker = Path(self.temp) / "ran"
        repository, job_id, state = self._job(("touch", str(marker)), docker="tls")
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("failed", "wordpress_exec_daemon_unsupported"), state)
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


def _daemon(temp):
    """A pinned engine; ``docker_host`` lets the earlier binding read it as well."""
    return {**_engine(temp), "docker_host": None}


def _live_process_identity(repository, job_id):
    """Record this test process as the job's live supervisor and child."""
    from sandbox.jobs.process import capture_process_identity
    identity = capture_process_identity(os.getpid())
    repository.put_process_identity(job_id, host_boot_id=identity.host_boot_id,
        supervisor_pid=identity.pid, supervisor_start_identity=identity.start_identity,
        supervisor_nonce_hash="0" * 64, child_pid=identity.pid, child_pgid=identity.pid,
        child_start_identity=identity.start_identity)


def _kill_group(pgid):
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGKILL)


def _group_listing(pgid):
    """``ps`` rows of one process group, for assertion messages."""
    listed = subprocess.run(["ps", "-eo", "pid,pgid,ppid,stat,args"], capture_output=True, text=True,
                            timeout=30).stdout.splitlines()
    return "\n".join(listed[:1] + [row for row in listed[1:] if row.split()[1] == str(pgid)])


def _spawned_then_gone(repository, job_id, nonce):
    """Record a Compose launcher (its own group) that then exits with its whole group."""
    from sandbox.jobs import exec_cessation
    launcher = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        return exec_cessation.record_spawned(repository.path, job_id, nonce, launcher.pid)
    finally:
        launcher.kill()
        launcher.wait()


def _exited_pid():
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


@contextlib.contextmanager
def _removal(side_effect, **options):
    """Settlement's Docker removal: by recorded ID, or a label check when none is recorded.

    One mock sees both, the label check as a call with no ID.
    """
    with mock.patch("sandbox.core.exec_remove_owned", side_effect=side_effect, **options) as removal, \
            mock.patch("sandbox.core.exec_label_clear",
                       side_effect=lambda binding: removal(binding, None), create=True):
        yield removal


def _gone(_binding, _container=None):
    return {"removed_verified": True, "removed": [], "detail": None}


def _still_there(_binding, _container=None):
    return {"removed_verified": False, "removed": [], "detail": "the recorded container still exists"}


class ExecCessationGuardTests(unittest.TestCase):
    """The registry's one terminal and release guard, the event writer, and the reaper."""

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)

    def _bound(self, *, fresh=False, **options):
        from sandbox.jobs import exec_cessation
        temp = self.temp
        if fresh:
            temp = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, temp, True)
        repository, service, job_id = _accepted_job(temp, **options)
        self.addCleanup(repository.close)
        binding, token = exec_cessation.bind(repository, job_id, _daemon(temp))
        return repository, service, job_id, binding, token

    def _resolve(self, repository, job_id, remover=_gone):
        from sandbox.jobs import exec_cessation
        with _removal(remover) as removal:
            with exec_cessation.settling(repository, job_id):
                return exec_cessation.resolve(repository, job_id), removal

    def test_a_bound_job_ends_only_after_its_create_is_accounted_for(self):
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id, binding, _ = self._bound()
        with self.assertRaises(ValueError):
            repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason="supervisor_lost")
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)
        outcome, removal = self._resolve(repository, job_id)
        self.assertEqual((outcome["status"], outcome["proof"]["source"]), ("proven", "create_never_sent"))
        # Never sent reached no Docker, so Docker is not asked.
        removal.assert_not_called()
        repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason="supervisor_lost")
        repository.release_leases(job_id)
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_sealed_launch_can_no_longer_send_its_create(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        self._resolve(repository, job_id)
        self.assertFalse(exec_cessation.begin_create(repository.path, job_id, binding["binding"]))

    def test_a_recorded_create_is_proven_by_its_container_id(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        self.assertTrue(exec_cessation.begin_create(repository.path, job_id, binding["binding"]))
        # An ID is recorded only for a create whose Compose was spawned.
        self.assertFalse(exec_cessation.record_created(repository.path, job_id, binding["binding"], CID))
        self.assertTrue(_spawned_then_gone(repository, job_id, binding["binding"]))
        self.assertTrue(exec_cessation.record_created(repository.path, job_id, binding["binding"], CID))
        outcome, removal = self._resolve(repository, job_id, _still_there)
        self.assertEqual(outcome["status"], "unverified")
        outcome, removal = self._resolve(repository, job_id)
        removal.assert_called_once_with(binding, CID)
        self.assertEqual((outcome["proof"]["source"], outcome["proof"]["container_id"]), ("docker", CID))
        repository.release_leases(job_id)

    def test_an_unknown_create_is_resolved_only_by_finding_its_container(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        _spawned_then_gone(repository, job_id, binding["binding"])
        with mock.patch("sandbox.core.exec_owned_containers", return_value=[]):
            outcome, removal = self._resolve(repository, job_id)
        self.assertEqual((outcome["status"], outcome["create"]), ("unverified", "unknown"))
        removal.assert_not_called()
        with mock.patch("sandbox.core.exec_owned_containers", return_value=[CID]):
            outcome, removal = self._resolve(repository, job_id)
        removal.assert_called_once_with(binding, CID)
        self.assertEqual(outcome["status"], "proven")
        (created,) = _events(repository, job_id, "exec_container_created")
        self.assertEqual((created["container_id"], created["source"]), (CID, "adopted"))

    def test_the_generic_event_writer_refuses_authority_events(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        forged = {"binding": binding["binding"], "removed_verified": True, "source": "docker",
                  "container_id": CID}
        for kind in ("exec_container_removed", "exec_container_created", "exec_launch_revoked",
                     "exec_create_sent", "exec_launch_authorized", "exec_container_bound"):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                repository.append_event(job_id, kind, forged)
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)
        self.assertEqual(_events(repository, job_id, "exec_container_removed"), [])
        del exec_cessation

    def test_a_forged_or_stale_proof_is_rejected(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import Lifecycle
        repository, _service, job_id, binding, _ = self._bound()
        nonce = binding["binding"]
        forgeries = (
            {"container": "sandbox-exec-" + "f" * 32, "removed_verified": True},
            {"binding": "f" * 32, "removed_verified": True, "source": "create_never_sent"},
            {"binding": nonce, "removed_verified": True, "source": "create_never_sent"},  # not sealed
            {"binding": nonce, "removed_verified": True, "source": "docker", "container_id": CID},
            {"binding": nonce, "removed_verified": False, "source": "docker"},
        )
        for forged in forgeries:
            with self.subTest(proof=forged):
                self.assertFalse(exec_cessation.record_proof(repository, job_id, forged, generation=0))
                _raw_event(repository, job_id, "exec_container_removed", forged)
                with self.assertRaises(ValueError):
                    repository.release_leases(job_id)
        # A proof planned before a later fence no longer applies.
        exec_cessation.mark_unverified(repository, job_id, {"reason": "test"})
        with mock.patch.object(exec_cessation, "fence_generation", side_effect=[0, 1]):
            with _removal(_gone):
                stale = exec_cessation.resolve(repository, job_id)
        self.assertEqual(stale["status"], "unverified")
        outcome, _ = self._resolve(repository, job_id)
        self.assertEqual(outcome["status"], "proven")
        repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason="supervisor_lost")
        repository.release_leases(job_id)

    def test_a_newer_proof_lifts_the_stop_fence(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, _binding, _ = self._bound()
        self._resolve(repository, job_id)
        exec_cessation.mark_unverified(repository, job_id, {"reason": "test"})
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)
        outcome, _ = self._resolve(repository, job_id)
        self.assertEqual(outcome["status"], "proven")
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
        _raw_event(repository, job_id, "exec_container_bound", {
            "container": "sandbox-exec-" + job_id, "binding": NONCE, **_daemon(self.temp)})
        _raw_event(repository, job_id, "exec_launch_authorized", {"binding": NONCE})
        _dead_process_identity(repository, job_id, child=True)
        docker = AssertionError("status called Docker")
        with _removal(docker, create=True), \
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

    def test_recovery_holds_an_unknown_launch_until_its_processes_are_gone(self):
        # The supervisor and child are gone, the launch intent was recorded
        # and no ID. While the launcher's group lives, or once it read "go",
        # Docker listing nothing proves nothing; a launcher gone without its
        # marker never ran Compose.
        from sandbox.jobs import exec_cessation
        repository, service, job_id, binding, _ = self._bound()
        exec_cessation.authorize(repository, job_id, binding)
        _dead_process_identity(repository, job_id, child=True)
        group = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(group.wait)
        self.addCleanup(group.kill)
        marker = Path(self.temp) / job_id / exec_cessation.GATE_MARKER_NAME
        marker.parent.mkdir()
        _raw_event(repository, job_id, "exec_create_sent", {"binding": binding["binding"]})
        _raw_event(repository, job_id, "exec_create_spawned",
                   {"binding": binding["binding"], "pid": _exited_pid(), "pgid": group.pid,
                    "gate_marker": str(marker)})
        with _removal(_gone), \
                mock.patch("sandbox.core.exec_owned_containers", return_value=[], create=True):
            plan = exec_cessation.recovery(repository, job_id)
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan.get("plan_digest"))
        self.assertNotEqual(done.get("status"), "released", (plan, done))
        self.assertEqual(_leases(repository, job_id), 1)
        self.assertIn(repository.get(job_id)["lifecycle"], {"running", "cancelling"})
        group.kill()
        group.wait()

        def settle():
            with _removal(_gone), \
                    mock.patch("sandbox.core.exec_owned_containers", return_value=[], create=True):
                plan = exec_cessation.recovery(repository, job_id)
                return plan, exec_cessation.recovery(repository, job_id, confirm=True,
                                                     expected_plan=plan.get("plan_digest"))
        # The launcher read "go" (its marker exists): an empty listing holds.
        marker.touch()
        plan, done = settle()
        self.assertNotEqual(done.get("status"), "released", (plan, done))
        self.assertEqual(_leases(repository, job_id), 1)
        # It never did: Compose never ran, and the job releases.
        marker.unlink()
        plan, done = settle()
        self.assertEqual((done.get("status"), done.get("proof")), ("released", "gate_unopened"),
                         (plan, done))
        self.assertEqual(_leases(repository, job_id), 0)

    def test_recovery_seals_a_launch_that_never_sent_its_create(self):
        from sandbox.jobs import exec_cessation
        repository, service, job_id, binding, _ = self._bound()
        _dead_process_identity(repository, job_id)
        service.get(job_id)
        with _removal(_gone):
            plan = exec_cessation.recovery(repository, job_id)
            self.assertEqual((plan["status"], plan["create"]), ("planned", "never_sent"), plan)
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan["plan_digest"])
        self.assertEqual((done["status"], done["proof"]), ("released", "create_never_sent"), done)
        self.assertFalse(exec_cessation.begin_create(repository.path, job_id, binding["binding"]))
        self.assertEqual(repository.get(job_id)["lifecycle"], "interrupted")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_an_unspawned_create_waits_for_the_child_then_counts_as_never_issued(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        from sandbox.jobs.process import capture_process_identity
        identity = capture_process_identity(child.pid)
        repository.put_process_identity(job_id, host_boot_id=identity.host_boot_id,
            supervisor_pid=identity.pid, supervisor_start_identity=identity.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=identity.pid, child_pgid=identity.pid,
            child_start_identity=identity.start_identity)
        outcome, removal = self._resolve(repository, job_id)
        self.assertEqual((outcome["status"], outcome["create"]), ("waiting", "unspawned"))
        removal.assert_not_called()
        # Waiting runs no probe, so it records no attempt either.
        self.assertEqual(_events(repository, job_id, "exec_cleanup_attempt"), [])
        child.kill()
        child.wait()
        outcome, removal = self._resolve(repository, job_id)
        self.assertEqual((outcome["status"], outcome["proof"]["source"]),
                         ("proven", "create_never_issued"))
        removal.assert_not_called()
        self.assertFalse(exec_cessation.record_spawned(repository.path, job_id, binding["binding"], 1))
        repository.release_leases(job_id)

    def test_the_retry_attempt_is_recorded_before_the_docker_check(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound()
        nonce = binding["binding"]
        exec_cessation.begin_create(repository.path, job_id, nonce)
        _spawned_then_gone(repository, job_id, nonce)
        exec_cessation.record_created(repository.path, job_id, nonce, CID)
        _dead_process_identity(repository, job_id, child=True)
        with _removal(_still_there) as removal:
            for _ in range(2):
                exec_cessation.reconcile_active(repository, retry_seconds=60)
        self.assertEqual(removal.call_count, 1)
        self.assertEqual(len(_events(repository, job_id, "exec_cleanup_attempt")), 1)

    def test_live_supervisors_do_not_fill_the_reconcile_limit(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
        repository, service, live = _accepted_job(self.temp, label="live")
        self.addCleanup(repository.close)
        lost = service.submit(JobSubmission("wordpress-exec", self.temp + "/b", "p2", "local", "lost",
                                            ("true",), 60, SourceIdentity("s")))["job_id"]
        repository.transition(lost, Lifecycle.RUNNING)
        for job_id in (live, lost):
            binding, _ = exec_cessation.bind(repository, job_id, _daemon(self.temp))
            exec_cessation.authorize(repository, job_id, binding)
        _live_process_identity(repository, live)
        _dead_process_identity(repository, lost, child=True)
        with _removal(_gone), \
                mock.patch("sandbox.core.remove_exec_container", side_effect=lambda name: {
                    "container": name, "removed_verified": True}, create=True), \
                mock.patch.object(exec_cessation, "SETTLE_SECONDS", 0, create=True):
            released = exec_cessation.reconcile_active(repository, limit=1)
        self.assertEqual(released, [lost])
        self.assertEqual(repository.get(live)["lifecycle"], "running")

    def _unknown(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.authorize(repository, job_id, binding)
        _dead_process_identity(repository, job_id, child=True)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        _spawned_then_gone(repository, job_id, binding["binding"])
        return repository, job_id

    def _release(self, repository, job_id, *, socket="S", listed=(), listings=None, **options):
        from sandbox.jobs import exec_cessation
        with mock.patch("sandbox.core.exec_socket", return_value=socket, create=True), \
                mock.patch("sandbox.core.exec_owned_containers",
                           **({"side_effect": listings} if listings is not None
                              else {"return_value": list(listed)})) as self.listing:
            release = {"reason": "the daemon dropped the create", "accept_live_client_risk": True,
                       **options}
            plan = exec_cessation.recovery(repository, job_id, release_unknown_create=True,
                                           **release)
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan.get("plan_digest"),
                                           release_unknown_create=True, **release)
        return plan, done

    def test_an_operator_releases_an_unknown_create_on_recorded_evidence(self):
        repository, job_id = self._unknown()
        plan, done = self._release(repository, job_id)
        self.assertEqual(plan["status"], "planned", plan)
        self.assertEqual(plan["release"]["evidence"], {
            "supervisor_gone": True, "child_gone": True, "launcher_gone": True,
            "launcher_group_gone": True, "daemon_answers": True, "socket_replaced": True,
            "labelled_containers": 0})
        self.assertEqual((done["status"], done["proof"]), ("released", "operator_release"), done)
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual(proof["reason"], "the daemon dropped the create")
        self.assertTrue(proof["actor"])
        self.assertEqual(proof["evidence"], plan["release"]["evidence"])
        self.assertEqual(repository.get(job_id)["lifecycle"], "interrupted")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_an_operator_release_is_refused_without_its_evidence(self):
        cases = {"a labelled container is listed": ({"listed": [CID]}, "no_labelled_container"),
                 "the daemon does not answer": ({"socket": None}, "daemon_answers"),
                 "no reason": ({"reason": " "}, "--reason"),
                 # The evidence cannot rule out a Compose client outside the
                 # launcher's group: the operator must accept that risk.
                 "the live-client risk is not accepted": ({"accept_live_client_risk": False},
                                                          "--accept-live-client-risk")}
        for case, (options, expected) in cases.items():
            with self.subTest(case=case):
                repository, job_id = self._unknown()
                plan, done = self._release(repository, job_id, **options)
                self.assertEqual(plan["status"], "refused", plan)
                self.assertIn(expected, plan["reason"])
                self.assertNotEqual(done.get("status"), "released")
                self.assertEqual(_leases(repository, job_id), 1)
        # Only an unknown create can be released this way.
        repository, _service, job_id, _binding, _ = self._bound(fresh=True)
        _dead_process_identity(repository, job_id, child=True)
        plan, _done = self._release(repository, job_id)
        self.assertIn("applies only to a create whose outcome is unknown", plan["reason"])

    def test_a_create_that_lands_between_plan_and_confirm_refuses_the_release(self):
        repository, job_id = self._unknown()
        plan, done = self._release(repository, job_id, listings=[[], [CID]])
        self.assertEqual(plan["status"], "planned", plan)
        self.assertNotEqual(done.get("status"), "released", done)
        self.assertIn("no_labelled_container", done.get("reason", ""))
        self.assertEqual(_leases(repository, job_id), 1)

    def test_a_live_compose_group_is_checked_before_docker_is_listed(self):
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.authorize(repository, job_id, binding)
        _dead_process_identity(repository, job_id, child=True)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        # The launcher exits; the Compose plugin it started lives on in its group.
        launcher = subprocess.Popen(["sh", "-c", "sleep 30 & sleep 1"], start_new_session=True)
        self.addCleanup(_kill_group, launcher.pid)
        self.assertTrue(exec_cessation.record_spawned(repository.path, job_id, binding["binding"],
                                                      launcher.pid))
        launcher.wait()
        plan, done = self._release(repository, job_id)
        self.assertEqual(plan["status"], "refused", plan)
        self.assertIn("launcher_group_gone", plan["reason"])
        self.assertEqual((plan["release"]["evidence"]["launcher_gone"],
                          plan["release"]["evidence"]["labelled_containers"]), (True, None))
        self.listing.assert_not_called()
        os.killpg(launcher.pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while not exec_cessation._group_gone(launcher.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        plan, done = self._release(repository, job_id)
        self.assertEqual((done["status"], done["proof"]), ("released", "operator_release"), done)

    def test_a_create_sent_while_sealing_waits_on_a_live_child_and_keeps_its_file(self):
        # The reconciler finds the create never sent, but the live child
        # sends it before the seal lands: the job waits, untouched.
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.authorize(repository, job_id, binding)
        gone = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
        dead = capture_process_identity(gone.pid)
        gone.wait()
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        alive = capture_process_identity(child.pid)
        repository.put_process_identity(job_id, host_boot_id=dead.host_boot_id,
            supervisor_pid=dead.pid, supervisor_start_identity=dead.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=alive.pid, child_pgid=alive.pid,
            child_start_identity=alive.start_identity)
        override = Path(tempfile.mkdtemp()) / job_id / exec_cessation.OVERRIDE_NAME
        self.addCleanup(shutil.rmtree, override.parent.parent, True)
        override.parent.mkdir()
        override.write_text("{}")
        real = exec_cessation._revoke

        def racing(repo, jid, current, **options):
            if not options:
                exec_cessation.begin_create(repository.path, job_id, binding["binding"],
                                            override=override)
            return real(repo, jid, current, **options)
        fences = _fences(repository, job_id)
        with mock.patch.object(exec_cessation, "_revoke", side_effect=racing), \
                _removal(_gone) as removal:
            outcome = exec_cessation.settle(repository, job_id)
        self.assertEqual(outcome["status"], "waiting", outcome)
        removal.assert_not_called()
        self.assertTrue(override.exists(), "the live child's Compose file was deleted")
        self.assertEqual(_events(repository, job_id, "exec_cleanup_attempt"), [])
        self.assertEqual(_fences(repository, job_id), fences)
        self.assertEqual(_events(repository, job_id, "exec_container_removed"), [])
        self.assertEqual(_leases(repository, job_id), 1)

    def test_startup_reconcile_leaves_a_job_waiting_on_its_live_child(self):
        # Global entry point: the supervisor is gone, the child lives and its
        # create was sent but not spawned. Startup must not fence it as lost.
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        repository, service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.authorize(repository, job_id, binding)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        gone = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
        dead = capture_process_identity(gone.pid)
        gone.wait()
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        alive = capture_process_identity(child.pid)
        repository.put_process_identity(job_id, host_boot_id=dead.host_boot_id,
            supervisor_pid=dead.pid, supervisor_start_identity=dead.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=alive.pid, child_pgid=alive.pid,
            child_start_identity=alive.start_identity)
        fences = _fences(repository, job_id)
        result = service.reconcile_startup()
        self.assertNotIn(job_id, result["interrupted"])
        state = repository.get(job_id)
        self.assertEqual(state["lifecycle"], "running", state)
        self.assertNotEqual(state.get("termination_reason"), exec_cessation.CLEANUP_REASON)
        self.assertEqual(_fences(repository, job_id), fences)
        self.assertEqual(_leases(repository, job_id), 1)
        # Once the child is gone the job is lost, and startup holds it.
        child.kill()
        child.wait()
        service.reconcile_startup()
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")
        self.assertEqual(_leases(repository, job_id), 1)

    def _lost_with_live_child(self, repository, job_id):
        """The supervisor is gone; the child lives on (a sleeping stand-in)."""
        from sandbox.jobs.process import capture_process_identity
        gone = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
        dead = capture_process_identity(gone.pid)
        gone.wait()
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        alive = capture_process_identity(child.pid)
        repository.put_process_identity(job_id, host_boot_id=dead.host_boot_id,
            supervisor_pid=dead.pid, supervisor_start_identity=dead.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=alive.pid, child_pgid=alive.pid,
            child_start_identity=alive.start_identity)
        return child

    def _launcher(self):
        launcher = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(launcher.wait)
        self.addCleanup(launcher.kill)
        return launcher.pid

    def _state(self, repository, job_id):
        from sandbox.jobs import exec_cessation
        with repository.transaction() as connection:
            return exec_cessation.creation(connection, job_id,
                                           exec_cessation._binding(connection, job_id))

    def test_a_recorded_cancel_refuses_the_spawn_record_the_id_and_the_start(self):
        # job-cancel commits cancelling before it signals; each of the child's
        # steps reads that in its own write transaction and refuses.
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import Lifecycle
        launcher = self._launcher()
        # The launch intent.
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        self.assertTrue(exec_cessation.begin_create(repository.path, job_id, nonce))
        repository.transition(job_id, Lifecycle.CANCELLING)
        self.assertFalse(exec_cessation.record_spawned(repository.path, job_id, nonce, launcher))
        self.assertEqual(self._state(repository, job_id), ("unspawned", None))
        # Accepting the ID.
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.begin_create(repository.path, job_id, nonce)
        self.assertTrue(exec_cessation.record_spawned(repository.path, job_id, nonce, launcher))
        repository.transition(job_id, Lifecycle.CANCELLING)
        self.assertFalse(exec_cessation.record_created(repository.path, job_id, nonce, CID))
        self.assertEqual(self._state(repository, job_id), ("unknown", None))
        # The start.
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.begin_create(repository.path, job_id, nonce)
        exec_cessation.record_spawned(repository.path, job_id, nonce, launcher)
        self.assertTrue(exec_cessation.record_created(repository.path, job_id, nonce, CID))
        self.assertTrue(exec_cessation.may_start(repository.path, job_id, nonce, CID))
        self.assertFalse(exec_cessation.may_start(repository.path, job_id, nonce, "f" * 64))
        repository.transition(job_id, Lifecycle.CANCELLING)
        self.assertFalse(exec_cessation.may_start(repository.path, job_id, nonce, CID))

    def test_go_is_written_after_the_intent_commits_outside_any_transaction(self):
        # Barrier at the moment "go" is written: another writer (job-cancel)
        # can begin its own write transaction, so no transaction is open and
        # the intent is already durable.
        import sqlite3
        import sandbox.core as core
        import sandbox.core._docker as docker
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.begin_create(repository.path, job_id, nonce)
        seen = {}

        class Spy:
            def __getattr__(self, name):
                return getattr(os, name)

            @staticmethod
            def write(descriptor, data):
                other = sqlite3.connect(str(repository.path), timeout=0)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    other.rollback()
                    seen["writer"] = "free"
                except sqlite3.OperationalError as exc:
                    seen["writer"] = str(exc)
                finally:
                    other.close()
                seen["state"] = self._state(repository, job_id)[0]
                return os.write(descriptor, data)
        with tempfile.TemporaryDirectory() as directory:
            _fake, on_path = _fake_docker(directory)
            path = Path(directory) / "exec-service.json"
            path.write_text(json.dumps({"name": "p", "services": {"exec": {"image": "x"}}}))
            engine = {**_engine(directory), "binding": NONCE}
            with on_path, mock.patch.object(docker, "os", Spy()), \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                result = core.exec_compose(
                    engine, "wp-unit", "sandbox-exec-" + JOB, path, "config", timeout=30,
                    on_spawn=lambda pid: exec_cessation.record_spawned(
                        repository.path, job_id, nonce, pid))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(seen, {"writer": "free", "state": "unknown"})

    def test_a_closed_gate_is_proven_even_with_the_engine_gone(self):
        # Phase 2 refused: the child records that "go" was never written. The
        # create is settled from that record, even with the engine gone; a
        # container Docker does list with the label holds the job.
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.begin_create(repository.path, job_id, nonce)
        self.assertTrue(_spawned_then_gone(repository, job_id, nonce))
        self.assertTrue(exec_cessation.record_gate_closed(repository.path, job_id, nonce))
        self.assertFalse(exec_cessation.record_created(repository.path, job_id, nonce, CID))
        with mock.patch("sandbox.core.exec_owned_containers", return_value=[CID], create=True):
            outcome, removal = self._resolve(repository, job_id, _still_there)
        self.assertEqual((outcome["status"], outcome["containers"]), ("unverified", [CID]))
        removal.assert_not_called()
        with mock.patch("sandbox.core.exec_owned_containers", return_value=None, create=True):
            outcome, removal = self._resolve(repository, job_id, _still_there)
        removal.assert_not_called()
        self.assertEqual((outcome["status"], outcome["proof"]["source"]), ("proven", "gate_closed"))
        self.assertEqual(_events(repository, job_id, "exec_cleanup_attempt"), [])
        repository.release_leases(job_id)

    def test_a_prelaunch_refusal_releases_with_the_engine_gone(self):
        # Sent but never released to Compose (a range refusal, say), and the
        # child gone: no Docker answer is needed to release.
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        _dead_process_identity(repository, job_id, child=True)
        engine_gone = {"removed_verified": False, "removed": [],
                       "detail": "the recorded Docker engine is unavailable or changed"}
        with mock.patch("sandbox.core.exec_owned_containers", return_value=None):
            outcome, removal = self._resolve(repository, job_id, lambda *_a: engine_gone)
        self.assertEqual((outcome["status"], outcome["proof"]["source"]),
                         ("proven", "create_never_issued"), outcome)
        removal.assert_not_called()
        self.assertEqual(_fences(repository, job_id), 0)
        repository.release_leases(job_id)

    _WORKER = r"""
import os, signal, subprocess, sys
from sandbox.core._docker import _exec_gate_argv
from sandbox.jobs import exec_cessation
registry, job_id, nonce, mode, folder = sys.argv[1:6]
sys.stdin.readline()  # recorded as the job's child first
read, write = os.pipe()
marker = os.path.join(folder, job_id, exec_cessation.GATE_MARKER_NAME)
creates = 'while [ ! -e "$1/release" ]; do sleep 0.05; done; touch "$1/container"'
launcher = subprocess.Popen(_exec_gate_argv(marker, ["/bin/sh", "-c", creates, "sh", folder]),
                            stdin=read)
os.close(read)
if not exec_cessation.record_spawned(registry, job_id, nonce, launcher.pid, gate_marker=marker):
    sys.exit(3)
if mode == "go":
    os.write(write, b"go\n")
os.kill(os.getpid(), signal.SIGKILL)
"""

    def _worker_dies(self, mode):
        """A child that records its launch intent (and, with ``go``, releases Compose), then is killed."""
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.authorize(repository, job_id, binding)
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / job_id).mkdir()
        exec_cessation.begin_create(repository.path, job_id, nonce)
        gone = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
        dead = capture_process_identity(gone.pid)
        gone.wait()
        worker = subprocess.Popen(
            [sys.executable, "-c", self._WORKER, str(repository.path), job_id, nonce, mode,
             str(folder)], stdin=subprocess.PIPE, start_new_session=True,
            cwd=str(Path(__file__).resolve().parents[1]))
        self.addCleanup(_kill_group, worker.pid)
        alive = capture_process_identity(worker.pid)
        repository.put_process_identity(job_id, host_boot_id=dead.host_boot_id,
            supervisor_pid=dead.pid, supervisor_start_identity=dead.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=alive.pid, child_pgid=worker.pid,
            child_start_identity=alive.start_identity)
        worker.stdin.write(b"go\n")
        worker.stdin.close()
        self.assertEqual(worker.wait(30), -signal.SIGKILL)
        return repository, job_id, folder, worker.pid

    def _docker_of(self, folder):
        container = folder / "container"

        def remove(_binding, container_id=None):
            if container_id is not None:
                container.unlink(missing_ok=True)
            gone = not container.exists()
            return {"removed_verified": gone, "removed": [],
                    "detail": None if gone else "the recorded container still exists"}
        listing = mock.patch("sandbox.core.exec_owned_containers", create=True,
                             side_effect=lambda *_a, **_k: [CID] if container.exists() else [])
        return listing, remove

    def _until_group_gone(self, pgid):
        from sandbox.jobs import exec_cessation
        deadline = time.monotonic() + 15
        while not exec_cessation._group_gone(pgid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(exec_cessation._group_gone(pgid), _group_listing(pgid))

    def test_a_worker_killed_right_after_the_intent_releases_once_its_launcher_is_gone(self):
        # Phase 1 committed, then the child died: "go" was never written, but
        # nothing records that. The launcher reads EOF and exits without
        # creating its marker; with the child and the launcher's group gone,
        # Compose provably never ran.
        from sandbox.jobs import exec_cessation
        repository, job_id, folder, group = self._worker_dies("intent")
        self.assertEqual(self._state(repository, job_id), ("unknown", None))
        self._until_group_gone(group)
        self.assertFalse((folder / job_id / exec_cessation.GATE_MARKER_NAME).exists())
        listing, remove = self._docker_of(folder)
        with listing, _removal(remove):
            outcome = exec_cessation.settle(repository, job_id)
        self.assertEqual((outcome["status"], outcome.get("proof")), ("released", "gate_unopened"),
                         outcome)
        self.assertFalse((folder / "container").exists())
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_worker_killed_right_after_go_is_held_then_adopted_and_removed(self):
        # "go" written, then the child died: Compose runs on. While its group
        # lives the job is held; once the create lands and the group is gone,
        # the labelled container is adopted and removed. Never leaked.
        from sandbox.jobs import exec_cessation
        repository, job_id, folder, group = self._worker_dies("go")
        listing, remove = self._docker_of(folder)
        with listing, _removal(remove) as removal:
            held = exec_cessation.settle(repository, job_id)
        self.assertEqual(held["status"], "unverified", held)
        removal.assert_not_called()
        self.assertEqual(_leases(repository, job_id), 1)
        self.assertTrue((folder / job_id / exec_cessation.GATE_MARKER_NAME).exists())
        (folder / "release").touch()
        self._until_group_gone(group)
        self.assertTrue((folder / "container").exists())
        with listing, _removal(remove):
            done = exec_cessation.settle(repository, job_id)
        self.assertEqual((done["status"], done.get("proof"), done.get("container")),
                         ("released", "docker", CID), done)
        self.assertFalse((folder / "container").exists())
        self.assertEqual(_leases(repository, job_id), 0)

    def test_the_first_state_the_plan_did_not_see_stops_resolve(self):
        # The plan saw the create never sent; the child sends it while the
        # seal is tried, and dies right after the first liveness check.
        # resolve stops at that first observation, never acting under the
        # old plan.
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        real = exec_cessation._revoke

        def racing(repo, jid, current, **options):
            if not options:
                exec_cessation.begin_create(repository.path, job_id, nonce)
            return real(repo, jid, current, **options)
        with mock.patch.object(exec_cessation, "_revoke", side_effect=racing), \
                mock.patch.object(exec_cessation, "_child_gone",
                                  side_effect=[False] + [True] * 5), \
                _removal(_gone) as removal:
            with exec_cessation.settling(repository, job_id):
                outcome = exec_cessation.resolve(repository, job_id, expected=("never_sent", None))
        self.assertEqual((outcome["status"], outcome.get("create")), ("waiting", "unspawned"),
                         outcome)
        removal.assert_not_called()
        self.assertEqual(_events(repository, job_id, "exec_container_removed"), [])
        self.assertEqual(_events(repository, job_id, "exec_cleanup_attempt"), [])
        self.assertEqual(len(_events(repository, job_id, "exec_launch_revoked")), 0)

    def _intent(self, repository, job_id, nonce, *, pid=None, pgid=None, marker=None, **extra):
        from sandbox.jobs import exec_cessation
        exec_cessation.begin_create(repository.path, job_id, nonce)
        _raw_event(repository, job_id, "exec_create_spawned", {
            "binding": nonce, "pid": pid or _exited_pid(), "pgid": pgid or _exited_pid(),
            **({} if marker is None else {"gate_marker": str(marker)}), **extra})

    def test_a_marker_read_that_is_not_a_clear_answer_is_unknown_not_absent(self):
        # The launcher, its group and the child are gone. Only a readable
        # directory without the file proves the launcher never read "go".
        from sandbox.jobs import exec_cessation
        cases = ("directory missing", "unreadable", "absent")
        for case in cases:
            with self.subTest(case=case):
                repository, _service, job_id, binding, _ = self._bound(fresh=True)
                _dead_process_identity(repository, job_id, child=True)
                root = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, root, True)
                marker = root / job_id / exec_cessation.GATE_MARKER_NAME
                if case != "directory missing":
                    marker.parent.mkdir()
                self._intent(repository, job_id, binding["binding"], marker=marker)
                real_stat = os.stat

                def stat(path, *args, **kwargs):
                    if case == "unreadable" and str(path) == str(marker):
                        raise PermissionError(13, "denied")
                    return real_stat(path, *args, **kwargs)
                with mock.patch.object(exec_cessation.os, "stat", side_effect=stat), \
                        mock.patch("sandbox.core.exec_owned_containers", return_value=[],
                                   create=True):
                    outcome, _removal_ = self._resolve(repository, job_id)
                if case == "absent":
                    self.assertEqual((outcome["status"], outcome["proof"]["source"]),
                                     ("proven", "gate_unopened"), outcome)
                else:
                    self.assertEqual(outcome["status"], "unverified", outcome)
                    self.assertIsNone(outcome["evidence"]["gate_opened"])

    def test_job_cancel_and_the_fence_commit_under_the_gate_lock(self):
        # While the child holds the gate lock (writing "go"), job-cancel and
        # the lost-supervisor fence wait for it; past their wait they commit
        # nothing. Once it is free, both go through.
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, service, job_id = _accepted_job(temp)
        self.addCleanup(repository.close)
        lock = Path(temp) / job_id / exec_cessation.GATE_LOCK_NAME
        lock.parent.mkdir(exist_ok=True)
        exec_cessation.bind(repository, job_id, _daemon(temp), gate_lock=lock)
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        alive = capture_process_identity(child.pid)
        repository.put_process_identity(job_id, host_boot_id=alive.host_boot_id,
            supervisor_pid=alive.pid, supervisor_start_identity=alive.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=alive.pid, child_pgid=alive.pid,
            child_start_identity=alive.start_identity)
        with mock.patch.object(exec_cessation, "GATE_LOCK_SECONDS", 0):
            with exec_cessation.gate_lock(lock):
                with self.assertRaises(RuntimeError) as busy:
                    service.cancel(job_id)
                self.assertEqual(str(busy.exception), "exec_gate_busy")
                self.assertEqual(repository.get(job_id)["lifecycle"], "running")
            service.cancel(job_id)
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")
        # The fence, for a job whose supervisor and child are gone.
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, _service, job_id = _accepted_job(temp)
        self.addCleanup(repository.close)
        lock = Path(temp) / job_id / exec_cessation.GATE_LOCK_NAME
        lock.parent.mkdir(exist_ok=True)
        exec_cessation.bind(repository, job_id, _daemon(temp), gate_lock=lock)
        _dead_process_identity(repository, job_id, child=True)
        with mock.patch.object(exec_cessation, "GATE_LOCK_SECONDS", 0):
            with exec_cessation.gate_lock(lock):
                exec_cessation.hold_unresolved(repository, job_id)
                self.assertEqual(repository.get(job_id)["lifecycle"], "running")
            exec_cessation.hold_unresolved(repository, job_id)
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")

    def test_the_launcher_is_judged_by_its_recorded_identity_and_boot(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        _dead_process_identity(repository, job_id, child=True)
        launcher = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(launcher.wait)
        self.addCleanup(launcher.kill)
        exec_cessation.begin_create(repository.path, job_id, nonce)
        self.assertTrue(exec_cessation.record_spawned(repository.path, job_id, nonce, launcher.pid))
        (spawned,) = _events(repository, job_id, "exec_create_spawned")
        observed = capture_process_identity(launcher.pid)
        self.assertEqual((spawned["start_identity"], spawned["boot_id"]),
                         (observed.start_identity, observed.host_boot_id))
        evidence = exec_cessation._launch_evidence(repository, job_id, binding)
        self.assertEqual((evidence["launcher_gone"], evidence["launcher_group_gone"]),
                         (False, False))
        # The PID now names another process (a different start time): gone.
        repository2, _service2, job2, binding2, _ = self._bound(fresh=True)
        _dead_process_identity(repository2, job2, child=True)
        self._intent(repository2, job2, binding2["binding"], pid=launcher.pid, pgid=launcher.pid,
                     start_identity="not-" + observed.start_identity, boot_id=observed.host_boot_id)
        evidence = exec_cessation._launch_evidence(repository2, job2, binding2)
        self.assertEqual(evidence["launcher_gone"], True)
        # A boot since the record ends the launcher and its group, whatever PID
        # and group are visible now.
        other_boot = "00000000-0000-4000-8000-000000000000"
        with mock.patch("sandbox.jobs.process._boot_id", return_value=other_boot):
            evidence = exec_cessation._launch_evidence(repository, job_id, binding)
        self.assertEqual((evidence["launcher_gone"], evidence["launcher_group_gone"]), (True, True))

    def test_a_lost_adoption_reports_the_state_the_child_moved_to(self):
        # Settlement lists one labelled container; before it can adopt it, the
        # live child records its own ID. The result is the child's state, and
        # waiting while the child runs.
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        _live_process_identity(repository, job_id)
        exec_cessation.begin_create(repository.path, job_id, nonce)
        self.assertTrue(exec_cessation.record_spawned(repository.path, job_id, nonce,
                                                      self._launcher()))

        def listing(*_args, **_kwargs):
            exec_cessation.record_created(repository.path, job_id, nonce, "e" * 64)
            return [CID]
        with mock.patch("sandbox.core.exec_owned_containers", side_effect=listing, create=True):
            outcome, removal = self._resolve(repository, job_id)
        self.assertEqual((outcome["status"], outcome.get("create")), ("waiting", "created"), outcome)
        removal.assert_not_called()
        self.assertEqual(self._state(repository, job_id), ("created", "e" * 64))

    def test_a_reused_child_pid_counts_as_gone(self):
        # The recorded child PID now names another live process (a different
        # start time): the job is not waiting on it.
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        observed = capture_process_identity(other.pid)

        def record(start_identity):
            repository.put_process_identity(job_id, host_boot_id=observed.host_boot_id,
                supervisor_pid=_exited_pid(), supervisor_start_identity="0",
                supervisor_nonce_hash="0" * 64, child_pid=other.pid, child_pgid=other.pid,
                child_start_identity=start_identity)
        record(observed.start_identity)
        self.assertTrue(exec_cessation.waiting_on_child(repository, job_id))
        record("not-" + observed.start_identity)
        self.assertFalse(exec_cessation.waiting_on_child(repository, job_id))
        outcome, removal = self._resolve(repository, job_id)
        self.assertEqual((outcome["status"], outcome["proof"]["source"]),
                         ("proven", "create_never_issued"), outcome)

    def test_the_lost_supervisor_fence_and_the_childs_create_cannot_interleave(self):
        # The fence reads the create as never sent; the live child tries to
        # send it right then. One write transaction: the child waits, the
        # fence lands, and the child's create is refused after it.
        import sqlite3
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.authorize(repository, job_id, binding)
        self._lost_with_live_child(repository, job_id)
        raced = {}

        def child_sends():
            other = sqlite3.connect(str(repository.path), timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            except sqlite3.OperationalError as exc:
                raced["blocked"] = str(exc)
                return
            finally:
                other.close()
            raced["sent"] = exec_cessation.begin_create(repository.path, job_id, nonce)

        def racing(real):
            def check(*args, **kwargs):
                result = real(*args, **kwargs)
                child_sends()
                return result
            return check
        real_waiting = getattr(exec_cessation, "_waiting", None)
        patches = [mock.patch.object(exec_cessation, "waiting_on_child",
                                     side_effect=racing(exec_cessation.waiting_on_child))]
        if real_waiting is not None:
            patches.append(mock.patch.object(exec_cessation, "_waiting",
                                             side_effect=racing(real_waiting)))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            exec_cessation.hold_unresolved(repository, job_id)
        state = repository.get(job_id)
        create = self._state(repository, job_id)[0]
        self.assertFalse(state["lifecycle"] == "cancelling" and create == "unspawned",
                         "a live child's create was fenced as lost")
        self.assertIn("locked", raced.get("blocked", ""), raced)
        self.assertEqual((state["lifecycle"], create), ("cancelling", "never_sent"))
        self.assertFalse(exec_cessation.begin_create(repository.path, job_id, nonce))
        self.assertEqual(_leases(repository, job_id), 1)

    def test_a_confirmed_plan_does_not_act_on_a_create_that_moved_on(self):
        # The plan saw the create never sent and its digest was confirmed;
        # the live child then creates before resolve runs. Nothing the plan
        # did not see is adopted, removed, fenced or released.
        from sandbox.jobs import exec_cessation
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        nonce = binding["binding"]
        exec_cessation.authorize(repository, job_id, binding)
        self._lost_with_live_child(repository, job_id)
        plan = exec_cessation.recovery(repository, job_id)
        self.assertEqual((plan["status"], plan["create"]), ("planned", "never_sent"), plan)
        launcher = self._launcher()
        real_digest = exec_cessation.digest
        calls = []

        def digest_then_child_creates(value):
            result = real_digest(value)
            calls.append(1)
            if len(calls) == 2:
                # settle's own check of the confirmed plan just passed.
                exec_cessation.begin_create(repository.path, job_id, nonce)
                exec_cessation.record_spawned(repository.path, job_id, nonce, launcher)
                exec_cessation.record_created(repository.path, job_id, nonce, CID)
            return result
        fences = _fences(repository, job_id)
        with mock.patch.object(exec_cessation, "digest", side_effect=digest_then_child_creates), \
                _removal(_gone) as removal:
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan["plan_digest"])
        self.assertEqual(len(calls), 2)
        removal.assert_not_called()
        # The child that moved it on still runs, so the job waits for it.
        self.assertEqual(done["status"], "waiting", done)
        self.assertEqual(self._state(repository, job_id), ("created", CID))
        self.assertEqual(_fences(repository, job_id), fences)
        self.assertEqual(_events(repository, job_id, "exec_container_removed"), [])
        self.assertEqual(repository.get(job_id)["lifecycle"], "running")
        self.assertEqual(_leases(repository, job_id), 1)

    def test_a_legacy_spawn_without_its_group_uses_the_childs_group(self):
        # 69700529 recorded only the launcher's PID; it ran in the child's group.
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.process import capture_process_identity
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.authorize(repository, job_id, binding)
        _dead_process_identity(repository, job_id, child=True)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        _raw_event(repository, job_id, "exec_create_spawned",
                   {"binding": binding["binding"], "pid": _exited_pid()})
        plan, done = self._release(repository, job_id)
        self.assertEqual(plan["status"], "planned", plan)
        self.assertTrue(plan["release"]["evidence"]["launcher_group_gone"])
        self.assertEqual((done["status"], done["proof"]), ("released", "operator_release"), done)
        # The same legacy event while the child's group still has a member.
        repository, _service, job_id, binding, _ = self._bound(fresh=True)
        exec_cessation.authorize(repository, job_id, binding)
        gone = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
        dead = capture_process_identity(gone.pid)
        gone.wait()
        member = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(member.wait)
        self.addCleanup(member.kill)
        repository.put_process_identity(job_id, host_boot_id=dead.host_boot_id,
            supervisor_pid=dead.pid, supervisor_start_identity=dead.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=dead.pid, child_pgid=member.pid,
            child_start_identity=dead.start_identity)
        exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        _raw_event(repository, job_id, "exec_create_spawned",
                   {"binding": binding["binding"], "pid": _exited_pid()})
        plan, _done = self._release(repository, job_id)
        self.assertEqual(plan["status"], "refused", plan)
        self.assertIn("launcher_group_gone", plan["reason"])
        self.listing.assert_not_called()

    def test_a_waiting_job_takes_no_place_in_the_limit_and_no_attempt(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
        from sandbox.jobs.process import capture_process_identity
        repository, service, waiting = _accepted_job(self.temp, label="waiting")
        self.addCleanup(repository.close)
        lost = service.submit(JobSubmission("wordpress-exec", self.temp + "/b", "p2", "local", "lost",
                                            ("true",), 60, SourceIdentity("s")))["job_id"]
        repository.transition(lost, Lifecycle.RUNNING)
        for job_id in (waiting, lost):
            binding, _ = exec_cessation.bind(repository, job_id, _daemon(self.temp))
            exec_cessation.authorize(repository, job_id, binding)
            if job_id == waiting:
                exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        # The waiting job's supervisor is gone; its child, which may still
        # start Compose, runs.
        gone = subprocess.Popen(["sleep", "0.3"], start_new_session=True)
        dead = capture_process_identity(gone.pid)
        gone.wait()
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        alive = capture_process_identity(child.pid)
        repository.put_process_identity(waiting, host_boot_id=dead.host_boot_id,
            supervisor_pid=dead.pid, supervisor_start_identity=dead.start_identity,
            supervisor_nonce_hash="0" * 64, child_pid=alive.pid, child_pgid=alive.pid,
            child_start_identity=alive.start_identity)
        _dead_process_identity(repository, lost, child=True)
        with _removal(_gone), mock.patch.object(exec_cessation, "SETTLE_SECONDS", 0, create=True):
            released = exec_cessation.reconcile_active(repository, limit=1)
        self.assertEqual(released, [lost])
        self.assertEqual(_events(repository, waiting, "exec_cleanup_attempt"), [])
        self.assertIn(repository.get(waiting)["lifecycle"], {"running", "cancelling"})

    def test_the_release_flags_reach_the_remote_and_need_a_job(self):
        from types import SimpleNamespace as Namespace
        import sandbox.commands.jobs_runtime as jobs_runtime
        options = dict(limit=200, json=True, confirm=False, expected_plan=None)
        with self.assertRaises(ValueError):
            jobs_runtime.cmd_job_reconcile({}, Namespace(job_id=None, remote=None,
                release_unknown_create=True, reason="r", **options))
        with self.assertRaises(ValueError):
            jobs_runtime.cmd_job_reconcile({}, Namespace(job_id="a" * 32, remote=None,
                release_unknown_create=True, reason=None, **options))
        sent = []

        class Transport:
            def __init__(self, **_kwargs):
                pass

            def control(self, remote, argv):
                sent.append((remote, argv))
                return {"ok": True}
        with self.assertRaises(ValueError):
            jobs_runtime.cmd_job_reconcile({}, Namespace(job_id="a" * 32, remote=None,
                release_unknown_create=False, reason=None, accept_live_client_risk=True,
                **options))
        with mock.patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport), \
                contextlib.redirect_stdout(io.StringIO()):
            jobs_runtime.cmd_job_reconcile({}, Namespace(job_id="a" * 32, remote="box",
                release_unknown_create=True, reason="dropped", accept_live_client_risk=True,
                **options))
        self.assertEqual(sent, [("box", ["job-reconcile", "--job-id", "a" * 32,
                                         "--release-unknown-create", "--reason", "dropped",
                                         "--accept-live-client-risk"])])

    def test_global_reconcile_honours_its_limit_in_the_docker_pass(self):
        from types import SimpleNamespace as Namespace
        import sandbox.commands.jobs_runtime as jobs_runtime
        from sandbox.jobs import exec_cessation
        repository, service, first = _accepted_job(self.temp, label="one")
        self.addCleanup(repository.close)
        second = service.submit(__import__("sandbox.jobs.models", fromlist=["JobSubmission"]).JobSubmission(
            "wordpress-exec", self.temp + "/b", "p2", "local", "two", ("true",), 60,
            __import__("sandbox.jobs.models", fromlist=["SourceIdentity"]).SourceIdentity("s")))["job_id"]
        from sandbox.jobs.models import Lifecycle
        repository.transition(second, Lifecycle.RUNNING)
        for job_id in (first, second):
            binding, _ = exec_cessation.bind(repository, job_id, _daemon(self.temp))
            exec_cessation.authorize(repository, job_id, binding)
            _dead_process_identity(repository, job_id, child=True)
        out = io.StringIO()
        with mock.patch.object(jobs_runtime, "durable_job_dependencies", return_value={"job_service": service}), \
                _removal(_gone), \
                mock.patch("sandbox.core.remove_exec_container", side_effect=lambda name: {
                    "container": name, "removed_verified": True}, create=True), \
                mock.patch.object(exec_cessation, "SETTLE_SECONDS", 0, create=True), \
                contextlib.redirect_stdout(out):
            jobs_runtime.cmd_job_reconcile({}, Namespace(limit=1, json=True, remote=None,
                                                         job_id=None, confirm=False, expected_plan=None))
        ended = [job_id for job_id in (first, second)
                 if repository.get(job_id)["lifecycle"] not in {"running", "cancelling"}]
        self.assertEqual(len(ended), 1, ended)

    def test_concurrent_reconcilers_run_one_docker_check_per_interval(self):
        from sandbox.jobs import exec_cessation
        from sandbox.jobs.registry import JobRepository
        repository, _service, job_id, binding, _ = self._bound()
        exec_cessation.authorize(repository, job_id, binding)
        _dead_process_identity(repository, job_id, child=True)
        _raw_event(repository, job_id, "exec_create_sent", {"binding": binding["binding"]})
        _raw_event(repository, job_id, "exec_container_created",
                   {"binding": binding["binding"], "container_id": CID, "source": "create"})
        calls = []

        def slow_failure(*_args, **_kwargs):
            calls.append(1)
            time.sleep(0.5)
            return _still_there(None)

        def reconciler():
            own = JobRepository(repository.path)
            try:
                exec_cessation.reconcile_active(own, retry_seconds=60)
            finally:
                own.close()
        with _removal(slow_failure):
            workers = [threading.Thread(target=reconciler) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(30)
        self.assertEqual(len(calls), 1)


class SupervisorErrorPathTests(unittest.TestCase):
    """An output-storage failure must not free the lease of a running container."""

    def _fail(self, remover, *, state="created", stopped=True):
        from sandbox.jobs import exec_cessation, supervisor
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, True)
        repository, _service, job_id = _accepted_job(temp)
        self.addCleanup(repository.close)
        binding, _token = exec_cessation.bind(repository, job_id, _daemon(temp))
        exec_cessation.authorize(repository, job_id, binding)
        if state in ("created", "unknown", "unspawned"):
            exec_cessation.begin_create(repository.path, job_id, binding["binding"])
        if state in ("created", "unknown"):
            _spawned_then_gone(repository, job_id, binding["binding"])
        if state == "unspawned":
            _dead_process_identity(repository, job_id, child=True)
        if state == "created":
            exec_cessation.record_created(repository.path, job_id, binding["binding"], CID)
        command = subprocess.Popen(["true"], start_new_session=True)
        command.wait()
        with _removal(remover) as removal, \
                mock.patch("sandbox.core.exec_owned_containers", return_value=[]), \
                mock.patch.object(supervisor, "_stop_failed_child", return_value=stopped):
            released = supervisor._finalize_exec_failure(
                command, {"job_id": job_id, "cancel_grace_seconds": 1}, repository,
                reason="output_storage_failed", completeness="write_failed",
                detail={"error": "OutputError"}, observed_descendants=set())
        return repository, job_id, released, removal

    def test_unproven_removal_fences_instead_of_failing(self):
        repository, job_id, released, _ = self._fail(_still_there)
        self.assertFalse(released)
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")
        self.assertEqual(_leases(repository, job_id), 1)

    def test_proven_removal_fails_the_job_and_releases(self):
        repository, job_id, released, removal = self._fail(_gone)
        self.assertTrue(released)
        self.assertEqual(removal.call_args.args[1], CID)
        self.assertEqual(repository.get(job_id)["lifecycle"], "failed")

    def test_a_group_that_did_not_stop_fences_without_asking_docker(self):
        repository, job_id, released, removal = self._fail(_gone, stopped=False)
        self.assertFalse(released)
        removal.assert_not_called()
        self.assertEqual(repository.get(job_id)["lifecycle"], "cancelling")
        self.assertEqual(_leases(repository, job_id), 1)

    def test_an_unknown_create_fences(self):
        repository, job_id, released, removal = self._fail(_gone, state="unknown")
        self.assertFalse(released)
        removal.assert_not_called()
        self.assertEqual(_leases(repository, job_id), 1)

    def test_a_create_sent_but_never_spawned_fails_the_job(self):
        repository, job_id, released, removal = self._fail(_gone, state="unspawned")
        self.assertTrue(released)
        removal.assert_not_called()
        self.assertEqual(repository.get(job_id)["lifecycle"], "failed")

    def test_a_create_never_sent_is_sealed_and_fails_the_job(self):
        repository, job_id, released, removal = self._fail(_gone, state="never_sent")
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
        self.addCleanup(self._clean)
        self._stack("up", "--no-start")
        self.neighbour = f"sandbox-exec-test-neighbour-{self.tag}"
        subprocess.run(["docker", "run", "-d", "--name", self.neighbour, "--cpus", "1",
                        "--memory", "256m", "--entrypoint", "sleep", self.image, "600"],
                       check=True, capture_output=True, timeout=120)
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
        if names:
            subprocess.run(["docker", "rm", "-f", *names], capture_output=True, timeout=60)
        subprocess.run(["docker", "compose", "-p", self.project, "-f", str(self.compose_file),
                        "down", "--remove-orphans"], capture_output=True, timeout=120)

    def _stack(self, *args, check=True):
        """The throwaway stack's own Compose project, as `sb up` drives it."""
        return subprocess.run(["docker", "compose", "-p", self.project, "-f", str(self.compose_file),
                               *args], check=check, capture_output=True, text=True, timeout=120)

    def _listed(self, name, *, running=False):
        return subprocess.run(["docker", "ps", *([] if running else ["-a"]), "--filter",
                               f"name=^/?{name}$", "--format", "{{.Names}}"],
                              capture_output=True, text=True, timeout=30).stdout.strip()

    def _owned(self, job_id, *, running=False):
        """Full IDs of the containers carrying the job's label."""
        return " ".join(sorted(subprocess.run(
            ["docker", "ps", *([] if running else ["-a"]), "-q", "--no-trunc", "--filter",
             f"label=sandbox.job={job_id}"], capture_output=True, text=True, timeout=30).stdout.split()))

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
        self.assertTrue(self._owned(job_id), _event_trail(repository, job_id))
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        with self.assertRaises(ValueError):
            repository.release_leases(job_id)

    def test_a_compose_plugin_that_outlives_the_docker_cli_keeps_the_lease(self):
        # The docker CLI is stopped at the deadline while a detached compose
        # process it started has yet to create the container.
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        pid_file = Path(self.temp) / "docker-slow-create" / "slow-create.pid"
        self.addCleanup(_kill_quietly, pid_file)
        with _docker_on_path(self.temp, "slow-create"):
            # 25 s: the command gets 5 s after the 20 s cleanup reserve.
            job_id = self._submit(service, ("sleep", "300"), 25, "slow")
            state = self._settled(service, job_id)
        self.assertEqual(state["termination_reason"], "exec_container_cleanup_unverified", state)
        self._released_only_after_the_late_container(repository, job_id)

    def test_a_create_registered_after_both_listings_keeps_the_lease(self):
        # The create call returns at once with an ID; the engine registers
        # the container 8 s later, from no process of the job.
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "delayed"), mock.patch.dict(os.environ, {"DELAYED_IMAGE": self.image}):
            job_id = self._submit(service, ("sleep", "300"), 60, "delayed")
            # Whatever fails, the late container appears 8 s after the create.
            self.addCleanup(self._remove_late, job_id, time.monotonic() + 15)
            state = self._settled(service, job_id)
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"), state)
        self.assertIn("outcome is unknown", json.loads(state["result_json"])["reason"])
        self._released_only_after_the_late_container(repository, job_id)

    def _remove_late(self, job_id, until):
        time.sleep(max(0.0, until - time.monotonic()))
        owned = self._owned(job_id).split()
        if owned:
            subprocess.run(["docker", "rm", "-f", *owned], capture_output=True, timeout=60)

    def _released_only_after_the_late_container(self, repository, job_id):
        from sandbox.jobs import exec_cessation
        self.assertEqual(_leases(repository, job_id), 1)
        # Before the container exists, Docker listing nothing proves nothing.
        if not self._owned(job_id):
            plan = exec_cessation.recovery(repository, job_id)
            done = exec_cessation.recovery(repository, job_id, confirm=True,
                                           expected_plan=plan.get("plan_digest"))
            if not self._owned(job_id):
                self.assertNotEqual(done.get("status"), "released", (plan, done))
        end = time.monotonic() + 60
        while time.monotonic() < end and not self._owned(job_id):
            time.sleep(.2)
        self.assertTrue(self._owned(job_id), "the late create never happened")
        self.assertEqual(_leases(repository, job_id), 1, "the lease was freed before the create")
        # Once the labelled container exists, recovery adopts its ID and removes it.
        plan = exec_cessation.recovery(repository, job_id)
        done = exec_cessation.recovery(repository, job_id, confirm=True,
                                       expected_plan=plan.get("plan_digest"))
        self.assertEqual(done["status"], "released", (plan, done))
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_foreign_container_with_the_jobs_name_is_left_alone(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        go = Path(self.temp) / "go"
        job_id = self._submit(service, ("true",), 60, "foreign", wrap=(
            "/bin/sh", "-c", 'while [ ! -e "$0" ]; do sleep 0.1; done; exec "$@"', str(go)))
        foreign = f"sandbox-exec-{job_id}"
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", foreign], capture_output=True, timeout=60)
        subprocess.run(["docker", "run", "-d", "--name", foreign, "--entrypoint", "sleep",
                        self.image, "600"], check=True, capture_output=True, timeout=120)
        go.touch()
        state = self._settled(service, job_id)
        self.assertEqual(self._listed(foreign, running=True), foreign,
                         "exec removed a container it does not own")
        self.assertEqual(state["lifecycle"], "succeeded", state)
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_the_one_off_containers_log_stays_within_its_cap(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id = self._submit(service, ("sh", "-c", "head -c 20000000 /dev/zero | tr '\\000' x; "
                                        "echo; echo done-writing; sleep 300"), 90, "logcap")
        end = time.monotonic() + 60
        while time.monotonic() < end and not self._owned(job_id, running=True):
            time.sleep(.2)
        container = self._owned(job_id, running=True)
        self.assertTrue(container, "the exec container never started")
        inspected = json.loads(subprocess.run(["docker", "inspect", container], capture_output=True,
                                              text=True, timeout=30).stdout)[0]
        self.assertEqual(inspected["HostConfig"]["LogConfig"],
                         {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}})
        folder = str(Path(inspected["LogPath"]).parent)
        size = None
        end = time.monotonic() + 60
        while time.monotonic() < end:
            tail = subprocess.run(["docker", "logs", "--tail", "2", container], capture_output=True,
                                  text=True, timeout=30)
            if "done-writing" in tail.stdout + tail.stderr:
                size = int(subprocess.run(
                    ["docker", "run", "--rm", "-v", f"{folder}:/c:ro", "--entrypoint", "sh", self.image,
                     "-c", "cat /c/*-json.log* | wc -c"], capture_output=True, text=True,
                    timeout=120).stdout.strip())
                break
            time.sleep(1)
        self.assertIsNotNone(size, "the 20 MB write never finished")
        # 20 MB written; json-file keeps one file of at most 1 MiB (plus one line).
        self.assertLess(size, int(1.2 * 1024 * 1024), size)
        state = self._settled(service, job_id)
        self.assertEqual(state["lifecycle"], "timed_out", state)
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)

    def _gated(self, service, label, argv=("true",)):
        """Submit a job whose child waits for the ``go`` file before it starts."""
        go = Path(self.temp) / f"go-{label}"
        job_id = self._submit(service, argv, 60, label, wrap=(
            "/bin/sh", "-c", 'while [ ! -e "$0" ]; do sleep 0.1; done; exec "$@"', str(go)))
        from sandbox.jobs import exec_cessation
        end = time.monotonic() + 30
        while time.monotonic() < end and exec_cessation.binding(service.repository, job_id) is None:
            time.sleep(.1)
        return job_id, go

    def test_a_restarted_engine_releases_a_launch_it_refused(self):
        # Same path and daemon, another socket: a launch is refused, and the
        # never-sent create is proven on the same daemon without the old socket.
        real = _docker_socket()
        if real is None:
            self.skipTest("the Docker engine is not on a unix socket")
        link, proxy_path = Path(self.temp) / "d.sock", Path(self.temp) / "p.sock"
        link.symlink_to(real)
        proxy = _SocketProxy(proxy_path, real)
        self.addCleanup(proxy.close)
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with mock.patch.dict(os.environ, {"DOCKER_HOST": f"unix://{link}"}):
            os.environ.pop("DOCKER_CONTEXT", None)
            job_id, go = self._gated(service, "socket")
            from sandbox.jobs import exec_cessation
            bound = exec_cessation.binding(repository, job_id)
            self.assertEqual((bound["endpoint"], bound["socket"]), (f"unix://{link}", str(link)))
            swap = Path(self.temp) / "swap.sock"
            swap.symlink_to(proxy_path)
            os.replace(swap, link)
            go.touch()
            state = self._settled(service, job_id)
        result = json.loads(service.read_output(job_id)["data"].strip().splitlines()[-1])
        self.assertEqual(result["reason"]["code"], "wordpress_exec_launch_refused", result)
        self.assertEqual(self._owned(job_id), "")
        # Ended, not fenced (the test driver exits 0 after printing the refusal).
        self.assertIn(state["lifecycle"], {"succeeded", "failed"}, state)
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual(proof["source"], "create_never_sent")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_context_changed_after_binding_does_not_redirect_the_job(self):
        real = _docker_socket()
        if real is None:
            self.skipTest("the Docker engine is not on a unix socket")
        config = Path(self.temp) / "docker-config"
        config.mkdir()
        plugins = Path.home() / ".docker" / "cli-plugins"
        if plugins.is_dir():
            (config / "cli-plugins").symlink_to(plugins)
        proxy_path = Path(self.temp) / "p.sock"
        proxy = _SocketProxy(proxy_path, real)
        self.addCleanup(proxy.close)
        name = f"exec-test-{self.tag}"
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with mock.patch.dict(os.environ, {"DOCKER_CONFIG": str(config), "DOCKER_CONTEXT": name}):
            os.environ.pop("DOCKER_HOST", None)
            subprocess.run(["docker", "context", "create", name, "--docker", f"host=unix://{real}"],
                           check=True, capture_output=True, timeout=30)
            job_id, go = self._gated(service, "context", ("sh", "-c", "echo ran"))
            from sandbox.jobs import exec_cessation
            self.assertEqual(exec_cessation.binding(repository, job_id)["endpoint"], f"unix://{real}")
            # The context now names another socket (the same daemon behind a proxy).
            subprocess.run(["docker", "context", "update", name, "--docker",
                            f"host=unix://{proxy_path}"], check=True, capture_output=True, timeout=30)
            go.touch()
            state = self._settled(service, job_id)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        self.assertIn("ran", service.read_output(job_id)["data"])
        self.assertEqual(proxy.connections, [], "a call followed the changed context")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_late_container_from_a_failed_create_is_adopted_then_removed(self):
        # The create call is killed at the command's timeout; its container
        # lands 2 s in. The adapter must not remove it: settlement records its
        # ID, removes it, and the job ends.
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        pid_file = Path(self.temp) / "docker-slow-create" / "slow-create.pid"
        self.addCleanup(_kill_quietly, pid_file)
        with _docker_on_path(self.temp, "slow-create"), mock.patch.dict(os.environ, {"SLOW_CREATE_DELAY": "2"}):
            job_id = self._submit(service, ("sleep", "300"), 30, "late")
            state = self._settled(service, job_id)
        self.assertEqual(state["lifecycle"], "timed_out", state)
        (created,) = _events(repository, job_id, "exec_container_created")
        self.assertEqual(created["source"], "adopted")
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual((proof["source"], proof["container_id"]), ("docker", created["container_id"]))
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_stack_convergence_and_exec_leave_each_others_containers_alone(self):
        # A real orphan: a service the stack had, then dropped from its file.
        declared = self.compose_file.read_text()
        self.compose_file.write_text(declared + f"  extra:\n    image: {self.image}\n"
                                                "    command: [\"true\"]\n")
        self._stack("up", "--no-start")
        self.compose_file.write_text(declared)
        orphan = f"{self.project}-extra-1"
        self.assertEqual(self._listed(orphan), orphan)
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with mock.patch.dict(os.environ, {"COMPOSE_REMOVE_ORPHANS": "1"}):
            job_id = self._submit(service, ("sleep", "300"), 60, "orphans")
            end = time.monotonic() + 60
            while time.monotonic() < end and not self._owned(job_id, running=True):
                time.sleep(.2)
            running = self._owned(job_id, running=True)
            self.assertTrue(running, "the exec container never started")
            # The exec create did not remove the stack's orphan.
            self.assertEqual(self._listed(orphan), orphan)
            # `sb up` converges the stack with --remove-orphans: the stack's
            # orphan goes, the exec container stays.
            self._stack("up", "--no-start", "--remove-orphans")
            self.assertEqual(self._listed(orphan), "")
            self.assertEqual(self._owned(job_id, running=True), running)
            state = self._settled(service, job_id)
        self.assertEqual(state["lifecycle"], "timed_out", state)
        self.assertEqual(self._owned(job_id), "")

    def test_dollars_in_environment_paths_and_argv_survive_one_interpolation(self):
        folder = Path(self.temp) / "cost$5"
        folder.mkdir()
        (folder / "marker").write_text("bind-ok")
        self.compose_file.write_text(
            "services:\n  wp:\n"
            f"    image: {self.image}\n    command: [\"true\"]\n"
            "    environment:\n      PRICE: \"cost$$5\"\n"
            "    volumes:\n"
            f"      - \"{str(folder).replace('$', '$$')}:/data\"\n")
        self._stack("up", "--no-start")
        version = subprocess.run(["docker", "compose", "version", "--short"], capture_output=True,
                                 text=True, timeout=30).stdout.strip()
        print(f"\ndocker compose {version}", file=sys.stderr)
        _repository, service, job_id, state, _receipt = self._run(
            "dollar", ("sh", "-c", 'printf "%s|%s|%s" "$PRICE" "$(cat /data/marker)" "$0"', "cost$5"),
            deadline=60)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        stdout = json.loads(service.read_output(job_id)["data"].strip().splitlines()[-1])["stdout"]
        self.assertEqual(stdout, "cost$5|bind-ok|cost$5")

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
        self.assertEqual((plan["status"], plan["create"], plan["container"]),
                         ("planned", "created", self._owned(job_id)), plan)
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
        self.assertEqual(self._owned(job_id), "")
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
        # The create was never sent, yet a container carries the label: it is
        # not the job's to remove, so it stays, is reported, and the job
        # keeps its lease. tearDown removes it.
        forged = self._owned(job_id, running=True)
        self.assertTrue(forged, f"the forged container is gone after the job {state['lifecycle']}")
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("cancelling", "exec_container_cleanup_unverified"), state)
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (1, 1))
        self.assertEqual(_events(repository, job_id, "exec_container_removed"), [])


    def _result(self, service, job_id):
        return json.loads(service.read_output(job_id)["data"].strip().splitlines()[-1])

    def test_exec_before_the_stack_is_up_is_refused_and_releases(self):
        # `sb down` (or no `sb up` yet): the stack's network does not exist.
        self._stack("down")
        repository, service, job_id, state, receipt = self._run("not-up", ("true",), deadline=60)
        result = self._result(service, job_id)
        self.assertEqual(result["reason"]["code"], "wordpress_exec_stack_not_up", result)
        self.assertIn("sb up", result["stderr"])
        self.assertEqual(receipt["outcome"], "refused")
        self.assertIn(state["lifecycle"], {"succeeded", "failed"}, state)
        (proof,) = _events(repository, job_id, "exec_container_removed")
        self.assertEqual(proof["source"], "create_never_sent")
        self.assertEqual(_events(repository, job_id, "exec_create_sent"), [])
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))
        self.assertEqual(self._owned(job_id), "")

    def test_a_url_fragment_and_a_token_shaped_value_pass_the_read_back(self):
        token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"
        self.compose_file.write_text(
            "services:\n  wp:\n"
            f"    image: {self.image}\n    command: [\"true\"]\n"
            f"    environment:\n      TOKEN: \"{token}\"\n")
        self._stack("up", "--no-start")
        # The registry refuses to persist a credential-like argv, so the token
        # is only in the environment and the command rebuilds it to compare.
        _repository, service, job_id, state, receipt = self._run("fragment", (
            "sh", "-c", 'test "$0" = "https://example.com/#section" && '
                        'test "$TOKEN" = "ghp_$(printf "A1b2C3d4%.0s" 1 2 3 4)E5f6" && echo matched',
            "https://example.com/#section"), deadline=60)
        self.assertEqual(state["lifecycle"], "succeeded", (state, self._result(service, job_id)))
        self.assertEqual(self._result(service, job_id)["stdout"], "matched\n")
        self.assertTrue(receipt["output_complete"])
        self.assertEqual(self._owned(job_id), "")

    def test_a_service_that_names_other_containers_is_refused_and_releases(self):
        self.compose_file.write_text(
            "services:\n  wp:\n"
            f"    image: {self.image}\n    command: [\"true\"]\n"
            "    volumes_from: [\"db:ro\"]\n"
            "  db:\n"
            f"    image: {self.image}\n    command: [\"sleep\", \"600\"]\n")
        self._stack("up", "--no-start")
        repository, service, job_id, _state, receipt = self._run("shape", ("true",), deadline=60)
        result = self._result(service, job_id)
        self.assertEqual(result["reason"]["code"], "wordpress_exec_unsupported_service_shape", result)
        self.assertIn("volumes_from", result["reason"]["detail"])
        self.assertEqual(receipt["outcome"], "refused")
        self.assertEqual(_events(repository, job_id, "exec_create_sent"), [])
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))

    def test_a_container_that_never_started_is_not_a_success(self):
        # The attach fails before Docker starts the created container; Docker
        # would answer wait with the created container's default 0.
        repository, service, job_id, state, receipt = self._run(
            "not-started", ("sh", "-c", "exit 7"), deadline=60, docker="start-fails")
        result = self._result(service, job_id)
        self.assertFalse(result["ok"], result)
        self.assertEqual((result["exit_code"], result["reason"]["code"]), (125, "exec_not_started"))
        self.assertEqual((receipt["started"], receipt["output_complete"]), (False, False))
        self.assertEqual(state["output_completeness"], "partial", state)
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))

    def test_an_operator_release_waits_for_the_compose_group_and_sees_a_late_create(self):
        # The Compose plugin outlives the docker CLI in the job's process
        # group and creates the container 15 s after "go". The supervisor,
        # the child and the CLI are killed one by one; the plugin lives on.
        from sandbox.jobs import exec_cessation
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "late-group"), \
                mock.patch.dict(os.environ, {"SLOW_CREATE_DELAY": "15"}):
            job_id = self._submit(service, ("sleep", "300"), 240, "late-group")
            # The spawn is recorded before "go"; the shim writes its PID file
            # only once the late creator runs, so wait for that before killing.
            started = Path(self.temp) / "docker-late-group" / "slow-create.pid"
            end = time.monotonic() + 60
            while time.monotonic() < end and not (
                    _events(repository, job_id, "exec_create_spawned") and started.exists()):
                time.sleep(.1)
            self.assertTrue(started.exists(), "the Compose stand-in never started its late create")
        (spawned,) = _events(repository, job_id, "exec_create_spawned")
        self.addCleanup(_kill_group, spawned["pgid"])
        process = repository.snapshot(job_id)["process"]
        self.assertEqual(spawned["pgid"], process["child_pgid"])
        before_kill = _group_listing(spawned["pgid"])
        for pid in (process["supervisor_pid"], process["child_pid"], spawned["pid"]):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(process["supervisor_pid"], 0)
        end = time.monotonic() + 30
        while time.monotonic() < end and not all(
                exec_cessation._process_gone(pid)
                for pid in (process["supervisor_pid"], process["child_pid"], spawned["pid"])):
            time.sleep(.1)
        self.assertEqual(self._owned(job_id), "", "the late create ran early")
        reason = "the daemon dropped the create"
        # The plugin's group is alive: no Docker listing is taken or trusted.
        plan = exec_cessation.recovery(repository, job_id, release_unknown_create=True, reason=reason,
                                       accept_live_client_risk=True)
        self.assertEqual(plan["status"], "refused", (plan, before_kill, _group_listing(spawned["pgid"])))
        self.assertIn("launcher_group_gone", plan["reason"])
        evidence = plan["release"]["evidence"]
        self.assertEqual((evidence["launcher_gone"], evidence["launcher_group_gone"],
                          evidence["labelled_containers"]), (True, False, None), evidence)
        # The late create lands and the group empties.
        end = time.monotonic() + 60
        while time.monotonic() < end and not (self._owned(job_id)
                                              and exec_cessation._group_gone(spawned["pgid"])):
            time.sleep(.2)
        self.assertTrue(self._owned(job_id), "the late create never happened")
        self.assertTrue(exec_cessation._group_gone(spawned["pgid"]))
        plan = exec_cessation.recovery(repository, job_id, release_unknown_create=True, reason=reason,
                                       accept_live_client_risk=True)
        self.assertEqual(plan["status"], "refused", plan)
        self.assertEqual(plan["release"]["evidence"]["labelled_containers"], 1)
        self.assertEqual(_leases(repository, job_id), 1)
        # Ordinary recovery adopts the late container's ID and removes it.
        plan = exec_cessation.recovery(repository, job_id)
        done = exec_cessation.recovery(repository, job_id, confirm=True,
                                       expected_plan=plan.get("plan_digest"))
        self.assertEqual(done["status"], "released", (plan, done))
        (created,) = _events(repository, job_id, "exec_container_created")
        self.assertEqual(created["source"], "adopted")
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)


def _docker_socket():
    """The unix socket path the ambient Docker engine listens on, or None."""
    host = os.environ.get("DOCKER_HOST")
    if not host:
        inspected = subprocess.run(["docker", "context", "inspect"], capture_output=True, text=True,
                                   timeout=30)
        try:
            host = json.loads(inspected.stdout)[0]["Endpoints"]["docker"]["Host"]
        except (ValueError, KeyError, IndexError, TypeError):
            return None
    return host[len("unix://"):] if host.startswith("unix://") else None


class _SocketProxy:
    """A unix socket at ``path`` that forwards every connection to ``target``."""

    def __init__(self, path, target):
        import socket
        self.socket, self.target = socket, target
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(path))
        self.server.listen(16)
        self.connections = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            upstream = self.socket.socket(self.socket.AF_UNIX)
            try:
                upstream.connect(self.target)
            except OSError:
                client.close()
                continue
            self.connections += [client, upstream]
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source, sink):
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                sink.sendall(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                sink.shutdown(self.socket.SHUT_WR)

    def close(self):
        self.server.close()
        for connection in self.connections:
            connection.close()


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
        # The stack's networks exist once `sb up` has run; exec attaches to them.
        subprocess.run(["docker", "compose", "-p", project, "-f", str(compose_file), "up", "--no-start"],
                       check=True, capture_output=True, timeout=300)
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
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                runtime.cmd_exec({}, _args(local=True, json=as_json))
                code = None
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue(), err.getvalue()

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

    def test_json_ok_follows_the_final_state_and_exit_code(self):
        # The acceptance said ok; a command that exits 23 did not succeed.
        code, out, _err = self._run(as_json=True)
        self.assertEqual(code, 23)
        self.assertIs(json.loads(out)["ok"], False)
        code, out, _err = self._run(as_json=True, state={"lifecycle": "succeeded", "exit_code": 0})
        self.assertIsNone(code)
        self.assertIs(json.loads(out)["ok"], True)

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


class RemoteFollowCleanupTests(unittest.TestCase):
    """Attached remote exec stops on an unproven cleanup, like the local loop."""

    def test_a_cancelling_job_with_unverified_cleanup_ends_the_follow_with_the_reconcile_command(self):
        job = "e" * 32
        statuses = []

        class Transport:
            def status(self, _remote, job_id, timeout):
                statuses.append(job_id)
                return {"ok": True, "job_id": job_id, "lifecycle": "cancelling",
                        "termination_reason": "exec_container_cleanup_unverified"}

            def read_output(self, _remote, job_id, **_kwargs):
                return {"ok": True, "job_id": job_id, "data": "partial\n", "cursor": "abc",
                        "has_more": False}

        out, err = io.StringIO(), io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as exited:
            runtime._follow_remote_exec(Transport(), "box", {"job_id": job}, job,
                                        SimpleNamespace(deadline_seconds=600), "default", as_json=False)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(exited.exception.code, 1)
        self.assertEqual(len(statuses), 1)
        self.assertEqual(out.getvalue(), "partial\n")
        self.assertIn(f"./sb job-reconcile --remote box --job-id {job}", err.getvalue())
