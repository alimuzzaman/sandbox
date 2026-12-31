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
REGISTRY_ID = "a" * 32
TARGET = {"DOCKER_HOST": "unix:///engine.sock"}
CID = "d" * 64


def _removed(_nonce=None, **_kwargs):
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
            mock.patch("sandbox.core._docker._stack_config", return_value=config):
        yield


_JOB_ENVIRONMENT = ("SANDBOX_DURABLE_JOB_ID", "SANDBOX_DURABLE_EXECUTION_KIND",
                    "SANDBOX_DURABLE_EXEC_RECEIPT", "SANDBOX_DURABLE_EXEC_REGISTRY_ID",
                    "SANDBOX_DURABLE_EXEC_REGISTRY", "SANDBOX_DURABLE_DEADLINE_AT")


@contextlib.contextmanager
def _exec_job(directory, job=JOB, kind="wordpress-exec", lifecycle="running"):
    """The environment a wordpress-exec supervisor gives its child; the launch nonce is fixed.

    The job's durable lifecycle, read once before the start, is ``lifecycle``.
    """
    receipt = Path(directory) / "exec-container.json"
    registry = Path(directory) / "registry.sqlite"
    with mock.patch.dict(os.environ, {
            "SANDBOX_DURABLE_JOB_ID": job, "SANDBOX_DURABLE_EXECUTION_KIND": kind,
            "SANDBOX_DURABLE_EXEC_RECEIPT": str(receipt),
            "SANDBOX_DURABLE_EXEC_REGISTRY_ID": REGISTRY_ID,
            "SANDBOX_DURABLE_EXEC_REGISTRY": str(registry),
            "SANDBOX_DURABLE_DEADLINE_AT": str(time.time() + 600)}), \
            mock.patch("secrets.token_hex", return_value=NONCE), \
            mock.patch("sandbox.jobs.exec_reaper.job_lifecycle", **(
                {"side_effect": lifecycle} if callable(lifecycle) else
                {"return_value": lifecycle})) as read:
        yield SimpleNamespace(receipt=receipt, registry=registry, lifecycle=read)


def _docker_calls(code=0, attached=None, running="false", stdout="child stdout\n",
                  stderr="child stderr\n", truncated=(), started_at="2026-11-30T00:00:00Z",
                  start_reason=None):
    def call(*args, **_kwargs):
        if args[0] == "start":
            return SimpleNamespace(returncode=code if attached is None else attached,
                                   stdout=stdout, stderr=stderr, termination_reason=start_reason,
                                   **{f"{stream}_truncated": True for stream in truncated})
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout=f"{running} {started_at}\n", stderr="",
                                   termination_reason=None)
        if args[0] == "wait":
            return SimpleNamespace(returncode=0, stdout=f"{code}\n", stderr="", termination_reason=None)
        raise AssertionError(args)
    return call


class WordPressExecTests(unittest.TestCase):
    def _invoke(self, directory, code=0, attached=None, running="false", problem=None,
                missing=None, truncated=(), started_at="2026-11-30T00:00:00Z",
                slow_read_back=0.0, timeout=45, stdout="child stdout\n", config=WP_CONFIG,
                created=None, docker_calls=None, owned=None, start_reason=None, removal=None,
                lifecycle="running", stack_running=True, engine=None):
        written = {}

        def compose(_instance, project, path, *args, **kwargs):
            written.update(project=project, args=args, path=path, kwargs=kwargs,
                           definition=json.loads(Path(path).read_text()))
            if isinstance(created, BaseException):
                raise created
            return created or SimpleNamespace(returncode=0, stdout="", stderr="",
                                              termination_reason=None)

        def listing(nonce, **kwargs):
            written.setdefault("listed", []).append((nonce, kwargs))
            if owned is not None:
                return owned(nonce, **kwargs) if callable(owned) else owned
            failed = created is not None and getattr(created, "returncode", 1) != 0
            return [CID] if "args" in written and not failed else []

        def round_trip(*_args, **_kwargs):
            time.sleep(slow_read_back)
            return problem
        with _wordpress_instance(directory, config=config), \
                _exec_job(directory, lifecycle=lifecycle) as context, \
                mock.patch("sandbox.core.exec_engine_target",
                           side_effect=engine or (lambda **_kwargs: dict(TARGET))) as target, \
                mock.patch("sandbox.core.exec_stack_running", **(
                    {"side_effect": stack_running} if isinstance(stack_running, BaseException)
                    else {"return_value": stack_running})) as stack, \
                mock.patch("sandbox.core.exec_definition_round_trips", side_effect=round_trip), \
                mock.patch("sandbox.core.exec_prerequisites", return_value=missing), \
                mock.patch("sandbox.core.exec_remove_owned", side_effect=removal or _removed) as remove, \
                mock.patch("sandbox.core.exec_owned_containers", side_effect=listing), \
                mock.patch("sandbox.core.exec_docker",
                           side_effect=docker_calls or _docker_calls(
                               code, attached, running, truncated=truncated,
                               started_at=started_at, stdout=stdout,
                               start_reason=start_reason)) as docker, \
                mock.patch("sandbox.core.exec_compose", side_effect=compose) as create:
            service = runtime_service({})
            self.assertIsNone(service.check("/project", "compose.exec"))
            result = service.invoke(OperationRequest("/project", "exec", arguments={
                "argv": ["php", "-r", "echo 'argv with $spaces';"], "timeout": timeout}))
            receipt = json.loads(context.receipt.read_text())
            left = (Path(directory) / "exec-service.json").exists()
        return SimpleNamespace(result=result, remove=remove, docker=docker, create=create,
                               written=written, context=context, receipt=receipt, left=left,
                               target=target, stack=stack)

    def test_exec_creates_then_starts_the_container_it_finds_by_its_nonce(self):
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
            self.assertEqual(run.written["listed"][0][0], NONCE)
            self.assertEqual([call.args[:2] for call in run.docker.call_args_list],
                             [("start", "-a"), ("inspect", "--format"), ("wait", CID)])
            self.assertEqual(run.docker.call_args_list[0].args[2], CID)
            # Cleanup is by the launch's nonce label.
            run.remove.assert_called_once_with(NONCE, target=TARGET)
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
        self.assertEqual(service["labels"], {"sandbox.job": JOB, "sandbox.job.binding": NONCE,
                                             "sandbox.job.kind": "wordpress-exec",
                                             "sandbox.job.registry": REGISTRY_ID})
        # The stack's own Compose project, for the running-wp check.
        self.assertEqual(definition["x-sandbox-stack"], "sandbox-wp-unit")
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
        self.assertEqual([call.args[0] for call in run.docker.call_args_list], ["start", "inspect"])
        self.assertEqual((run.receipt["started"], run.receipt["exit_code"],
                          run.receipt["output_complete"]), (False, None, False))
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_an_unanswered_state_inspect_is_unknown_not_never_started(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, running="", started_at="")
        self.assertEqual(run.result.data["reason"]["code"], "exec_attach_failed")
        self.assertEqual(run.result.data["exit_code"], 125)
        self.assertIsNone(run.receipt["started"])

    def test_a_create_that_leaves_no_single_container_starts_nothing_and_still_cleans_up(self):
        for owned in ([], [CID, "e" * 64]):
            with self.subTest(listed=len(owned)), tempfile.TemporaryDirectory() as directory:
                run = self._invoke(directory, owned=owned)
            self.assertEqual(run.docker.call_args_list, [])
            self.assertFalse(run.result.ok)
            self.assertEqual(run.result.data["reason"]["code"], "wordpress_exec_service_unavailable")
            # Whatever the create left is removed by its nonce all the same.
            run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_preflight_shares_the_commands_budget_with_no_floor(self):
        # The read-back uses the whole 1 s budget: nothing is created, and
        # the job reports a timeout instead of getting a fresh second.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, slow_read_back=1.1)
        run.create.assert_not_called()
        self.assertEqual(run.result.data["reason"]["code"], "exec_timed_out")
        self.assertEqual(run.result.data["exit_code"], 124)
        self.assertEqual(run.receipt["outcome"], "deadline_exceeded")

    def test_the_create_gets_the_absolute_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory)
        kwargs = run.written["kwargs"]
        self.assertIsInstance(kwargs["deadline"], float)
        self.assertLessEqual(kwargs["deadline"] - time.monotonic(), 45)

    def test_output_over_the_results_own_bound_is_reported_capped(self):
        # The runner reported no truncation, but the result's 1 MiB bound
        # clips what is shown: that pass counts too.
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, code=0, stdout="x" * (1_048_576 + 100))
        self.assertTrue(run.result.data["stdout_truncated"])
        self.assertEqual((run.receipt["output_capped"], run.receipt["output_complete"]),
                         (True, False))

    def test_a_cancel_during_the_command_is_a_cancel_and_removes_by_nonce(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, start_reason="cancelled")
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_cancelled", 130))
        self.assertEqual(run.receipt["outcome"], "cancelled")
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_a_budget_spent_after_the_create_is_a_timeout_and_removes_by_nonce(self):
        def slow(_nonce, **_kwargs):
            time.sleep(1.1)
            return [CID]
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, owned=slow)
        self.assertEqual(run.docker.call_args_list, [])
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_timed_out", 124))
        self.assertEqual(run.receipt["outcome"], "deadline_exceeded")
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_outcome_probes_share_the_commands_budget(self):
        calls = []
        normal = _docker_calls()

        def docker(*args, **kwargs):
            calls.append((args[0], kwargs.get("timeout")))
            if args[0] != "start" and (kwargs.get("timeout") is None or kwargs["timeout"] <= 0):
                return None  # exec_docker gives no answer once its budget is spent
            if args[0] == "start":
                time.sleep(1.2)  # the command itself runs to the end of the budget
            return normal(*args, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, timeout=1, docker_calls=docker)
        self.assertEqual(calls[0][0], "start")
        self.assertTrue(all(timeout is not None and timeout <= 1 for _name, timeout in calls[1:]),
                        calls)
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_timed_out", 124))
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_a_range_refusal_is_a_prelaunch_refusal(self):
        import sandbox.core as core
        refusal = core.ExecLaunchRefused("the stack's network range was not prepared: store unavailable")
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, created=refusal)
        data = run.result.data
        self.assertEqual((data["exit_code"], data["reason"]["code"]),
                         (126, "wordpress_exec_launch_refused"))
        self.assertIn("network range", data["reason"]["detail"])
        self.assertEqual(run.receipt["state"], "refused")
        self.assertFalse(run.left)

    def test_create_stderr_truncation_is_flagged_from_the_create(self):
        # Nothing started; the shown stderr is the create's, cut at its cap.
        created = SimpleNamespace(returncode=1, stdout="", stderr="create failed\n",
                                  termination_reason=None, stderr_truncated=True)
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, created=created)
        self.assertIn("create failed", run.result.data["stderr"])
        self.assertTrue(run.result.data.get("stderr_truncated"))
        self.assertNotIn("stdout_truncated", run.result.data)
        run.remove.assert_called_once_with(NONCE, target=TARGET)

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

    def test_a_stack_that_is_not_up_is_refused_before_anything_is_created(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, missing="the stack's network 'sandbox-wp-unit_default' "
                                                  "does not exist")
        self.assertFalse(run.result.ok)
        self.assertEqual(run.result.data["reason"]["code"], "wordpress_exec_stack_not_up")
        self.assertIn("sb up", run.result.data["stderr"])
        self.assertEqual(run.receipt["outcome"], "refused")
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
        self.assertEqual([call.args[0] for call in broken.docker.call_args_list], ["start", "inspect"])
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
        self.assertFalse(run.left)

    def test_a_container_left_behind_is_left_to_the_sweep_not_the_result(self):
        # The command succeeded; removal did not confirm. The job still ends
        # with the command's result, and the leftover is the sweep's.
        def unconfirmed(_nonce, **_kwargs):
            return {"removed_verified": False, "removed": [], "detail": "Docker did not answer"}
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, removal=unconfirmed)
        self.assertTrue(run.result.ok)
        self.assertEqual(run.result.data["exit_code"], 0)
        self.assertFalse(run.result.data["container_removed"])
        self.assertIn("cleanup sweep", run.result.data["stderr"])

    def test_a_job_no_longer_running_never_starts_its_command(self):
        # Read once right before `docker start`: a job cancelled (or ended)
        # while its container was created never runs the command; the
        # created container is removed by its nonce.
        cases = {"cancelling": "exec_cancelled", "cancelled": "exec_cancelled",
                 "interrupted": "exec_interrupted", None: "exec_interrupted"}
        for lifecycle, code in cases.items():
            with self.subTest(lifecycle=lifecycle), tempfile.TemporaryDirectory() as directory:
                run = self._invoke(directory, lifecycle=lifecycle)
            self.assertEqual(run.docker.call_args_list, [])
            self.assertFalse(run.result.ok)
            data = run.result.data
            self.assertEqual((data["reason"]["code"], data["exit_code"]), (code, 130))
            self.assertEqual(data["reason"]["job_lifecycle"], lifecycle or "unreadable")
            self.assertIn("the command did not run", data["stderr"])
            self.assertEqual(run.receipt["outcome"], "cancelled")
            run.remove.assert_called_once_with(NONCE, target=TARGET)
            run.context.lifecycle.assert_called_once_with(str(run.context.registry), JOB)

    def test_the_lifecycle_is_read_after_the_create_and_before_the_start(self):
        order = []
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, owned=lambda *_a, **_k: order.append("listed") or [CID],
                               lifecycle=lambda *_a: order.append("lifecycle") or "running",
                               docker_calls=lambda *args, **_k: order.append(args[0]) or
                               _docker_calls()(*args))
        self.assertTrue(run.result.ok)
        self.assertEqual(order[:3], ["listed", "lifecycle", "start"])

    def test_a_stack_that_stopped_after_the_create_never_starts_the_command(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, stack_running=False)
        self.assertEqual(run.docker.call_args_list, [])
        data = run.result.data
        self.assertEqual((data["exit_code"], data["reason"]["code"]),
                         (126, "wordpress_exec_stack_not_up"))
        self.assertIn("sb up", data["stderr"])
        self.assertEqual(run.receipt["outcome"], "refused")
        run.stack.assert_called_once()
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_an_engine_that_stops_answering_before_the_start_refuses(self):
        import sandbox.core as core
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, stack_running=core.ExecEngineUnavailable("no answer"))
        self.assertEqual(run.result.data["reason"]["code"], "wordpress_exec_launch_refused")
        self.assertEqual(run.docker.call_args_list, [])
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_every_docker_call_of_the_launch_uses_the_engine_resolved_once(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory)
        self.assertTrue(run.result.ok)
        run.target.assert_called_once()
        self.assertEqual(run.written["kwargs"]["target"], TARGET)
        self.assertTrue(all(kwargs["target"] == TARGET for _nonce, kwargs in run.written["listed"]))
        self.assertTrue(all(call.kwargs["target"] == TARGET for call in run.docker.call_args_list))
        self.assertEqual(run.stack.call_args.kwargs["target"], TARGET)

    def test_an_engine_that_cannot_be_resolved_creates_nothing(self):
        import sandbox.core as core

        def unresolved(**_kwargs):
            raise core.ExecEngineUnavailable("the docker CLI's current context could not be read")
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, engine=unresolved)
        run.create.assert_not_called()
        self.assertEqual(run.result.data["reason"]["code"], "wordpress_exec_launch_refused")
        self.assertIn("current context", run.result.data["reason"]["detail"])

    def test_a_start_client_that_times_out_is_a_timeout_and_removes_by_nonce(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(directory, start_reason="timeout")
        self.assertEqual((run.result.data["reason"]["code"], run.result.data["exit_code"]),
                         ("exec_timed_out", 124))
        self.assertEqual(run.receipt["outcome"], "deadline_exceeded")
        run.remove.assert_called_once_with(NONCE, target=TARGET)

    def test_no_container_starts_outside_a_wordpress_exec_job(self):
        cases = {"direct call": None, "runtime-exec job from an older controller": "runtime-exec"}
        for case, kind in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    _wordpress_instance(directory), contextlib.ExitStack() as stack, \
                    mock.patch("sandbox.core.exec_compose") as compose:
                stack.enter_context(mock.patch.dict(os.environ))
                for variable in _JOB_ENVIRONMENT:
                    os.environ.pop(variable, None)
                if kind is not None:
                    stack.enter_context(_exec_job(directory, kind=kind))
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": ["true"], "timeout": 45}))
            self.assertFalse(result.ok)
            self.assertEqual(result.data["reason"]["code"], "wordpress_exec_requires_job")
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
                "wp-unit", job_id=JOB, project="sandbox-exec-" + JOB, argv=["true"], nonce=NONCE,
                registry=REGISTRY_ID)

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

    def test_the_stack_config_is_read_unredacted_without_compose_selectors(self):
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
                mock.patch.dict(os.environ, {"COMPOSE_PROFILES": "other", "DOCKER_HOST": "unix:///x"}):
            config = docker._stack_config("wp-unit", "wp")
        self.assertEqual(config, WP_CONFIG)
        self.assertIs(runs[0]["redact"], False)
        self.assertEqual(runs[1]["argv"][-4:], ["config", "--format", "json", "wp"])
        self.assertNotIn("COMPOSE_PROFILES", runs[1]["env"])
        self.assertEqual(runs[1]["env"]["DOCKER_HOST"], "unix:///x")

    def test_prerequisites_name_the_first_missing_network_or_volume(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        definition = {"networks": {"default": {"external": True, "name": "stack_default"}},
                      "volumes": {"wpdata": {"external": True, "name": "stack_wpdata"}},
                      "x-sandbox-stack": "stack"}
        for missing, expected in ((set(), None), ({"stack_default"}, "network 'stack_default'"),
                                  ({"stack_wpdata"}, "volume 'stack_wpdata'"),
                                  ({"wp"}, "wp service is not running")):
            def inspect(noun, _verb, *args, **_kwargs):
                if noun == "ps":
                    # The stack's own wp container, by its Compose labels.
                    self.assertIn("label=com.docker.compose.project=stack", args)
                    self.assertIn("label=com.docker.compose.service=wp", args)
                    self.assertIn("status=running", args)
                    return SimpleNamespace(returncode=0, stderr="", termination_reason=None,
                                           stdout="" if "wp" in missing else "e" * 64 + "\n")
                absent = args[-1] in missing
                return SimpleNamespace(
                    returncode=1 if absent else 0, stdout="", termination_reason=None,
                    stderr=f"Error response from daemon: {noun} {args[-1]} not found" if absent else "")
            with self.subTest(missing=missing), \
                    mock.patch.object(docker, "exec_docker", side_effect=inspect):
                problem = core.exec_prerequisites(definition)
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
        # The CLI failed for another reason, or gave no answer: an engine failure.
        for case, answer in {"other error": failed, "no answer": None}.items():
            with self.subTest(case=case), \
                    mock.patch.object(docker, "exec_docker", return_value=answer), \
                    self.assertRaises(core.ExecEngineUnavailable):
                core.exec_prerequisites(definition)
        with mock.patch.object(docker, "exec_docker", return_value=absent):
            self.assertIn("network 'stack_default'", core.exec_prerequisites(definition))

# Stands in for the docker CLI and engine, keeping containers as folders:
# `compose ... -f exec-service.json config` prints the file back;
# `compose ... -f exec-service.json up --no-start ... exec` creates one from the
# generated service; `start -a ID` runs it in its own session (a container
# outlives its client) and relays its streams; ps, inspect, wait and rm act on
# the folders by ID. Every call's DOCKER_HOST, DOCKER_CONTEXT and
# COMPOSE_REMOVE_ORPHANS are logged. FAKE_DOCKER_CREATE=lost acknowledges a
# create that never lands; =hang creates the container and never returns.
# A container's Created time is its folder's "created" file (FAKE_DOCKER_AGE
# seconds in the past at create).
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
    # Compose's own labels: the project (-p) and the service.
    project = argv[argv.index("-p") + 1]
    (folder / "labels.json").write_text(json.dumps({
        **service["labels"], "com.docker.compose.project": project,
        "com.docker.compose.service": "exec", "com.docker.compose.oneoff": "False"}))
    (folder / "command.json").write_text(json.dumps([*service["entrypoint"], *service["command"]]))
    created = time.time() - float(os.environ.get("FAKE_DOCKER_AGE", "0"))
    (folder / "created").write_text(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(created))
                                    + ".123456789Z")
    if os.environ.get("FAKE_DOCKER_CREATE") == "hang":
        time.sleep(300)
elif argv[0] == "context":
    if argv[1] == "show":
        print("fake")
    elif "--format" in argv and argv[argv.index("--format") + 1].startswith("{{json .Name}}"):
        tls = {"docker": ["ca.pem"]} if os.environ.get("FAKE_DOCKER_CONTEXT_TLS") else {}
        print(json.dumps(os.environ.get("DOCKER_CONTEXT") or "fake"),
              json.dumps(os.environ.get("FAKE_DOCKER_ENDPOINT", "unix:///fake-engine.sock")),
              json.dumps(tls), sep="\t")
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
elif argv[0] == "ps" and "label=com.docker.compose.service=wp" in argv:
    # The stack's own running wp container: FAKE_DOCKER_STACK_DOWN=1 has
    # none; =after-create none once an exec container exists.
    down = os.environ.get("FAKE_DOCKER_STACK_DOWN")
    created = state.is_dir() and any(state.iterdir())
    if not (down == "1" or (down == "after-create" and created)):
        print("e" * 64)
elif argv[0] == "ps":
    wanted = [argv[i + 1][len("label="):].split("=", 1) for i, item in enumerate(argv)
              if item == "--filter" and argv[i + 1].startswith("label=")]
    for folder in sorted(state.iterdir()) if state.is_dir() else ():
        if all(labels(folder).get(key) == value for key, value in wanted):
            print(folder.name)
elif argv[0] == "inspect" and argv[argv.index("--format") + 1].startswith("{{.Id}}\t"):
    import re
    names = re.findall(r'index .Config.Labels "([^"]+)"', argv[argv.index("--format") + 1])
    missing = False
    for container in argv[argv.index("--format") + 2:]:
        folder = state / container
        if not folder.is_dir():
            missing = True
            continue
        print(folder.name, (folder / "created").read_text(),
              *(json.dumps(labels(folder).get(name)) for name in names), sep="\t")
    sys.exit(1 if missing else 0)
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
        sys.stderr.write("Error response from daemon: removal of container is already in progress\n")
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
        "FAKE_DOCKER_STATE": str(state), **environment})


def _kill_fake_containers(state):
    for folder in state.iterdir() if state.is_dir() else ():
        with contextlib.suppress(OSError, ValueError):
            os.killpg(int((folder / "pid").read_text()), signal.SIGKILL)


class WordPressExecContainerTests(unittest.TestCase):
    """Run real children through exec_compose() and the fake docker on PATH."""

    def _exec(self, argv, timeout, **environment):
        import sandbox.core._docker as docker
        with tempfile.TemporaryDirectory() as directory:
            state, on_path = _fake_docker(directory, **environment)
            self.addCleanup(_kill_fake_containers, state)
            with on_path, _wordpress_instance(directory), _exec_job(directory) as context, \
                    mock.patch.object(docker, "_require_local_docker_runtime"), \
                    mock.patch("sandbox.remote_network.runtime.default_runtime", return_value=None):
                # An ambient setting that must not reach an exec call.
                os.environ.update({"COMPOSE_REMOVE_ORPHANS": "1"})
                result = runtime_service({}).invoke(OperationRequest("/project", "exec", arguments={
                    "argv": list(argv), "timeout": timeout}))
                record = json.loads(context.receipt.read_text())
                left = sorted(item.name for item in state.iterdir())
                _kill_fake_containers(state)
                log = Path(directory) / "fake-docker-calls.log"
                calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.calls = calls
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

    def test_no_compose_selector_reaches_an_exec_call(self):
        self._exec(["true"], timeout=60)
        self.assertTrue(self.calls)
        self.assertEqual({orphans for _host, _context, orphans, _argv in self.calls}, {None})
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

    def test_a_create_that_lists_no_container_starts_nothing(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_CREATE="lost")
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "wordpress_exec_service_unavailable")
        self.assertNotIn("start", [argv[0] for *_rest, argv in self.calls])
        self.assertEqual(left, [])

    def test_a_create_that_times_out_is_removed_by_its_nonce(self):
        # The create landed but never answered: its ID was never learned, and
        # the container is still removed by the launch's nonce label.
        result, left, _ = self._exec(["true"], timeout=3, FAKE_DOCKER_CREATE="hang")
        self.assertEqual(result.data["reason"]["code"], "exec_timed_out")
        self.assertEqual(left, [])
        self.assertIn("rm", [argv[0] for *_rest, argv in self.calls])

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

    def test_a_stopped_stack_is_refused_before_any_create(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_STACK_DOWN="1")
        self.assertEqual(result.data["reason"]["code"], "wordpress_exec_stack_not_up")
        self.assertIn("wp service is not running", result.data["stderr"])
        self.assertFalse([argv for *_rest, argv in self.calls if argv[:1] == ["compose"]])
        self.assertEqual((left, record["outcome"]), ([], "refused"))

    def test_a_stack_that_stops_after_the_create_never_starts_and_is_cleaned_up(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_STACK_DOWN="after-create")
        self.assertEqual(result.data["reason"]["code"], "wordpress_exec_stack_not_up")
        self.assertFalse([argv for *_rest, argv in self.calls if argv[:1] == ["start"]])
        # The created container went with the launch's nonce.
        self.assertEqual((left, record["outcome"]), ([], "refused"))

    def test_a_context_switch_cannot_split_the_launch_across_engines(self):
        with mock.patch.dict(os.environ, {"DOCKER_CONTEXT": "other",
                                          "FAKE_DOCKER_ENDPOINT": "unix:///resolved.sock"}):
            os.environ.pop("DOCKER_HOST", None)
            result, left, _record = self._exec(["true"], timeout=60)
        self.assertTrue(result.ok, result.data)
        resolve, *launch = self.calls
        self.assertEqual(resolve[3][:2], ["context", "inspect"])
        self.assertTrue(launch)
        # Every later call (preflight, create, nonce lookup, start, inspect,
        # wait and removal) names the resolved endpoint and no context.
        self.assertEqual({(host, context) for host, context, _orphans, _argv in launch},
                         {("unix:///resolved.sock", None)}, launch)
        verbs = [argv[0] for *_rest, argv in launch]
        for verb in ("compose", "ps", "start", "inspect", "wait", "rm"):
            self.assertIn(verb, verbs)
        self.assertEqual(left, [])

    def test_a_removal_that_fails_leaves_the_container_to_the_sweep(self):
        result, left, record = self._exec(["true"], timeout=30, FAKE_DOCKER_RM_FAILS="1")
        # The command's own result stands; the leftover is the sweep's.
        self.assertTrue(result.ok)
        self.assertFalse(result.data["container_removed"])
        self.assertIn("cleanup sweep", result.data["stderr"])
        self.assertEqual(len(left), 1)
        self.assertEqual(record["outcome"], "completed")


class ExecEngineTargetTests(unittest.TestCase):
    """One engine per launch: DOCKER_HOST, or the current context's endpoint."""

    def _target(self, answer, **environment):
        import sandbox.core as core
        import sandbox.core._docker as docker
        calls = []

        def inspect(*args, **kwargs):
            calls.append((args, kwargs))
            return answer
        with mock.patch.object(docker, "exec_docker", side_effect=inspect), \
                mock.patch.dict(os.environ, environment):
            for name in ("DOCKER_HOST", "DOCKER_CONTEXT"):
                if name not in environment:
                    os.environ.pop(name, None)
            try:
                return core.exec_engine_target(), calls
            except core.ExecEngineUnavailable as exc:
                return exc, calls

    @staticmethod
    def _answer(name, host, tls):
        return SimpleNamespace(returncode=0, stderr="", termination_reason=None,
                               stdout="\t".join(json.dumps(item) for item in (name, host, tls)) + "\n")

    def test_docker_host_wins_without_asking_the_cli(self):
        target, calls = self._target(None, DOCKER_HOST="tcp://10.0.0.2:2375", DOCKER_CONTEXT="x")
        self.assertEqual((target, calls), ({"DOCKER_HOST": "tcp://10.0.0.2:2375"}, []))

    def test_the_current_contexts_endpoint_is_pinned_as_docker_host(self):
        target, calls = self._target(self._answer("desktop", "unix:///u/.docker/run/docker.sock", {}),
                                     DOCKER_CONTEXT="desktop")
        self.assertEqual(target, {"DOCKER_HOST": "unix:///u/.docker/run/docker.sock"})
        self.assertEqual(calls[0][0][:2], ("context", "inspect"))

    def test_a_context_with_tls_material_is_pinned_by_name(self):
        target, _calls = self._target(self._answer("secure", "tcp://h:2376", {"docker": ["ca.pem"]}))
        self.assertEqual(target, {"DOCKER_CONTEXT": "secure"})

    def test_an_unreadable_context_is_an_engine_failure(self):
        import sandbox.core as core
        for answer in (None, SimpleNamespace(returncode=1, stdout="", stderr="x",
                                             termination_reason=None),
                       self._answer("", "", {})):
            with self.subTest(answer=answer):
                target, _calls = self._target(answer)
                self.assertIsInstance(target, core.ExecEngineUnavailable)

    def test_the_pinned_engine_replaces_the_ambient_one_and_sweeps_keep_the_ambient(self):
        import sandbox.core._docker as docker
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///ambient", "DOCKER_CONTEXT": "other",
                                          "COMPOSE_PROFILES": "x", "DOCKER_CONFIG": "/cfg"}):
            pinned = docker._exec_environment({"DOCKER_HOST": "unix:///pinned"})
            ambient = docker._exec_environment()
        self.assertEqual(pinned["DOCKER_HOST"], "unix:///pinned")
        self.assertNotIn("DOCKER_CONTEXT", pinned)
        self.assertEqual(pinned["DOCKER_CONFIG"], "/cfg")
        self.assertEqual((ambient["DOCKER_HOST"], ambient["DOCKER_CONTEXT"]),
                         ("unix:///ambient", "other"))
        self.assertNotIn("COMPOSE_PROFILES", pinned)
        self.assertNotIn("COMPOSE_PROFILES", ambient)

    def test_the_stack_check_names_the_stacks_own_running_wp(self):
        import sandbox.core as core
        import sandbox.core._docker as docker
        seen = []

        def ps(*args, **kwargs):
            seen.append((args, kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="", termination_reason=None)
        with mock.patch.object(docker, "exec_docker", side_effect=ps):
            self.assertFalse(core.exec_stack_running({"x-sandbox-stack": "sandbox-wp-unit"},
                                                     target=TARGET))
            # A definition without its stack is never "running".
            self.assertFalse(core.exec_stack_running({}))
        ((args, kwargs),) = seen
        self.assertEqual(kwargs["target"], TARGET)
        for item in ("status=running", "label=com.docker.compose.project=sandbox-wp-unit",
                     "label=com.docker.compose.service=wp", "label=com.docker.compose.oneoff=False"):
            self.assertIn(item, args)
        with mock.patch.object(docker, "exec_docker", return_value=None), \
                self.assertRaises(core.ExecEngineUnavailable):
            core.exec_stack_running({"x-sandbox-stack": "s"})


class ExecComposeTests(unittest.TestCase):
    """exec_compose(): one budget, typed pre-launch refusals, bounded and private output."""

    def _compose(self, *, deadline=None, session_error=None):
        import sandbox.core as core
        import sandbox.core._docker as docker
        runs = []

        @contextlib.contextmanager
        def session(*_args, **_kwargs):
            if session_error is not None:
                raise session_error
            yield [], ()

        class Runner:
            def __init__(self, **_kwargs):
                pass

            def run(self, argv, **kwargs):
                runs.append((argv, kwargs))
                return SimpleNamespace(returncode=0, stdout="", stderr="", termination_reason=None)
        with mock.patch.object(docker, "_require_local_docker_runtime"), \
                mock.patch.object(docker.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(docker, "range_compose_session", session), \
                mock.patch("sandbox.services.BoundedProcessRunner", Runner), \
                mock.patch.dict(os.environ, {"COMPOSE_REMOVE_ORPHANS": "1"}):
            try:
                return core.exec_compose("wp-unit", "sandbox-exec-" + JOB, "/x/exec-service.json",
                                         "up", "--no-start", timeout=30, deadline=deadline), runs
            except core.ExecLaunchRefused as exc:
                return exc, runs

    def test_compose_runs_in_the_jobs_project_without_the_dotenv_or_selectors(self):
        result, runs = self._compose()
        self.assertEqual(result.returncode, 0)
        ((argv, kwargs),) = runs
        self.assertEqual(argv[:7], ["docker", "compose", "--env-file", os.devnull, "-p",
                                    "sandbox-exec-" + JOB, "-f"])
        self.assertNotIn("COMPOSE_REMOVE_ORPHANS", kwargs["env"])
        self.assertLessEqual(kwargs["timeout"], 30)

    def test_a_spent_absolute_deadline_starts_nothing(self):
        import sandbox.core as core
        result, runs = self._compose(deadline=time.monotonic() - 1)
        self.assertIsInstance(result, core.ExecLaunchRefused)
        self.assertEqual(runs, [])

    def test_a_range_prepare_refusal_raises_with_its_reason(self):
        import sandbox.core as core
        result, runs = self._compose(session_error=RuntimeError("range store unavailable"))
        self.assertIsInstance(result, core.ExecLaunchRefused)
        self.assertIn("range store unavailable", str(result))
        self.assertEqual(runs, [])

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

    def test_the_range_preparations_config_read_gets_what_is_left(self):
        import sandbox.core._docker as docker
        captured = {}

        def default_runtime(*, compose_config, workspace_of):
            captured["read"] = compose_config
            return None
        reads = []
        with mock.patch("sandbox.remote_network.runtime.default_runtime", side_effect=default_runtime), \
                mock.patch.object(docker, "_compose_config",
                                  side_effect=lambda name, **kwargs: reads.append(kwargs) or {}):
            with docker.range_compose_session("wp-unit", ["up"], deadline=time.monotonic() + 5):
                pass
            captured["read"]("wp-unit")
            self.assertLessEqual(reads[-1]["timeout"], 5)
            with docker.range_compose_session("wp-unit", ["up"], deadline=time.monotonic() - 1):
                pass
            with self.assertRaises(ValueError):
                captured["read"]("wp-unit")
            with docker.range_compose_session("wp-unit", ["up"]):
                pass
            captured["read"]("wp-unit")
            self.assertEqual(reads[-1], {})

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
    # Only names the real sandbox_core module defines: a name it lacks here would
    # hide an AttributeError the CLI hits (resolve_registered_instance did).
    return SimpleNamespace(
        registry_find_instance=REGISTRY.get,
        load_project_config=lambda _root, label="default": {"kind": "wordpress"},
    )


def _fake_resolve(root, label=None):
    return next((record for record in REGISTRY.values()
                 if record["root"] == str(root) and label in (None, record["label"])), None)




class FakeCoreMatchesTheRealModule(unittest.TestCase):
    def test_every_fake_core_name_exists_on_sandbox_core(self):
        import sandbox_core
        missing = [name for name in vars(_fake_core()) if not hasattr(sandbox_core, name)]
        self.assertEqual(missing, [])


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
            mock.patch.object(runtime, "resolve_registered_instance", side_effect=_fake_resolve),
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

    def test_in_instance_reads_the_config_file_of_its_job(self):
        os.environ["SANDBOX_EXEC_CONFIG_FILE"] = "e2e/sandbox.config.json"
        requests, loads = [], []
        self.dependencies["target_service"] = SimpleNamespace(
            resolve=lambda request: requests.append(request) or _target("/projects/a"))
        core = _fake_core()
        core.load_project_config = lambda root, **fields: loads.append(fields) or {"kind": "compose"}
        with mock.patch.object(runtime, "_core", return_value=core):
            runtime.cmd_exec({}, _args(in_instance=True, local=True, json=False, timeout=100,
                                       resolved_instance="a-qa", label="qa"))
        self.assertEqual(requests[0].config_file, "e2e/sandbox.config.json")
        self.assertEqual(loads, [{"label": "qa", "config_file": "e2e/sandbox.config.json"}])
        self.assertEqual(self.service.invoke.call_args.args[0].arguments["config_file"],
                         "e2e/sandbox.config.json")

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
        from sandbox.jobs import exec_reaper
        for workspace in ("one", "two"):
            self.dependencies["target_service"] = SimpleNamespace(
                resolve=lambda _request, w=workspace: SimpleNamespace(
                    **{**vars(_target("/projects/a")), "workspace_label": w}))
            runtime.cmd_exec({}, _args(local=True, detach=True, label="qa", workspace=workspace))
        self.assertEqual([item.workspace_label for item in self.submissions], ["one", "two"])
        keys = {exec_reaper.row_lock_key({"project_root": item.project_root,
                                             "submission_json": json.dumps({"argv": list(item.argv)})})
                for item in self.submissions}
        self.assertEqual(keys, {exec_reaper.instance_lock_key("/projects/a", "qa")})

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
                mock.patch.object(runtime, "resolve_registered_instance", side_effect=_fake_resolve), \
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


_TERMINAL = {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}


def _submit(service, temp, kind, argv, deadline, *, label="default"):
    from sandbox.jobs.models import JobSubmission, SourceIdentity
    return service.submit(JobSubmission(kind, temp, "p", "local", label, tuple(argv),
                                        deadline, SourceIdentity("source")))["job_id"]


def _wait_terminal(service, job_id, wait=60):
    end = time.monotonic() + wait
    while time.monotonic() < end:
        state = service.get(job_id)
        if state["lifecycle"] in _TERMINAL:
            return state
        time.sleep(.1)
    raise AssertionError(f"job {job_id} did not reach a terminal state: {state}")


def _submit_and_wait(service, temp, kind, argv, deadline, *, label="default", wait=60):
    job_id = _submit(service, temp, kind, argv, deadline, label=label)
    return job_id, _wait_terminal(service, job_id, wait)


def _leases(repository, job_id):
    with repository.transaction() as connection:
        return connection.execute("SELECT COUNT(*) FROM workspace_leases WHERE job_id=?",
                                  (job_id,)).fetchone()[0]


def _fences(repository, job_id):
    with repository.transaction() as connection:
        return connection.execute("SELECT COUNT(*) FROM job_events WHERE job_id=? "
                                  "AND kind='supervisor_stop_uncertain'", (job_id,)).fetchone()[0]


def _docker_on_path(directory, mode):
    """A ``docker`` first on PATH.

    ``log`` stands in for the engine: it appends each call's argv to
    ``calls.log`` and lists no container. The others wrap the real CLI:
    ``rm-fails`` refuses only ``rm``; ``slow-create`` starts the exec create
    (``compose up`` with a copy of its generated file) in a detached session
    after ``SLOW_CREATE_DELAY`` (20) seconds, recording its PID in
    ``slow-create.pid``, while the CLI it replaces never returns;
    ``delayed`` acknowledges the create and makes its container appear 8 s
    later from a process that carries none of the job's environment, as a
    slow engine would; ``start-fails`` fails ``docker start`` as an attach
    error before the start does.
    """
    real = shutil.which("docker") or "/usr/bin/docker"
    folder = Path(directory) / f"docker-{mode}"
    folder.mkdir(exist_ok=True)
    bodies = {
        "log": f'echo "$*" >> "{folder}/calls.log"\nexit 0\n',
        "rm-fails": f'if [ "$1" = rm ]; then echo "simulated rm -f failure" >&2; exit 1; fi\nexec {real} "$@"\n',
        "slow-create": (
            'case " $* " in *" compose "*" up "*)\n'
            f'  exec {sys.executable} {folder}/slow.py "$@";;\nesac\n'
            f'exec {real} "$@"\n'),
        "delayed": (
            'case " $* " in *" compose "*" up "*)\n'
            f'  exec {sys.executable} {folder}/delayed.py "$@";;\nesac\n'
            f'exec {real} "$@"\n'),
        "start-fails": ('if [ "$1" = start ]; then echo "Error: attach failed" >&2; exit 1; fi\n'
                        f'exec {real} "$@"\n'),
    }
    if mode == "delayed":
        (folder / "delayed.py").write_text(_DELAYED_CREATE.replace("REAL", repr(real)))
    if mode == "slow-create":
        (folder / "slow.py").write_text(
            _SLOW_CREATE.replace("REAL", repr(real)).replace("FOLDER", repr(str(folder))))
    script = folder / "docker"
    # A sweep of the previous job may be starting this script right now, and Linux
    # refuses to write to a file that is being executed. So put a new file in its place.
    fresh = folder / "docker.new"
    fresh.write_text("#!/bin/sh\n" + bodies[mode])
    fresh.chmod(0o755)
    fresh.replace(script)
    return mock.patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"})


def _docker_log(directory):
    log = Path(directory) / "docker-log" / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _sweeps(directory, scope, *, at_least=0, wait=15):
    """The sweep listings the ``log`` docker saw, waiting for ``at_least`` of them.

    The end-of-job sweep runs after the job's terminal state is written.
    """
    end = time.monotonic() + wait
    while True:
        found = [call for call in _docker_log(directory)
                 if call == f"ps -aq --no-trunc --filter label=sandbox.job.registry={scope}"]
        if len(found) >= at_least or time.monotonic() >= end:
            return found
        time.sleep(.1)


# The `slow-create` shim: Compose reads its file at once, so the copy stands
# in for the file the job deletes when the command ends.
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
# with an empty environment (no job ID) creates the labelled container 8 s
# later.
_DELAYED_CREATE = r"""
import json, os, subprocess, sys
real, argv = REAL, sys.argv[1:]
labels = {}
for index, item in enumerate(argv):
    if item == "-f" and argv[index + 1].endswith("exec-service.json"):
        service = next(iter(json.load(open(argv[index + 1]))["services"].values()))
        labels.update(service["labels"])
    if item == "-p":
        labels["com.docker.compose.project"] = argv[index + 1]
        labels["com.docker.compose.service"] = "exec"
image = os.environ["DELAYED_IMAGE"]
flags = " ".join("--label " + json.dumps(k + "=" + v) for k, v in labels.items())
subprocess.Popen(["setsid", "env", "-i", "PATH=/usr/bin:/bin", "sh", "-c",
                  f"sleep 8; exec {real} run -d {flags} --entrypoint sleep {image} 300"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""


def _container_receipt(record, exit_code):
    body = json.dumps({"schema": 1, **record})
    return ("/bin/sh", "-c", f"printf '%s' \"{body.replace(chr(34), chr(92) + chr(34))}\" > "
            f'"$SANDBOX_DURABLE_EXEC_RECEIPT"; exit {exit_code}')


def _kill_quietly(pid_file):
    with contextlib.suppress(OSError, ValueError):
        os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)


class ExecSupervisorTests(unittest.TestCase):
    """The real supervisor, with a shell standing in for the exec child."""

    PRINT_ENV = ('printf "%s|%s|%s" "${SANDBOX_DURABLE_DEADLINE_AT:-}" '
                 '"${SANDBOX_DURABLE_EXEC_RECEIPT:-}" "${SANDBOX_DURABLE_EXEC_REGISTRY_ID:-}"')

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)

    def _job(self, argv, deadline=40):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "log"):
            job_id, state = _submit_and_wait(service, self.temp, "wordpress-exec", argv, deadline,
                                             label="w" + uuid.uuid4().hex[:8])
        return repository, service, job_id, state

    def _receipt_job(self, record, exit_code):
        return self._job(_container_receipt(record, exit_code))

    def test_only_wordpress_exec_jobs_see_the_exec_environment(self):
        from sandbox.jobs import exec_reaper
        repository, service = _real_service(self.temp)
        self.addCleanup(repository.close)
        started = time.time()
        with _docker_on_path(self.temp, "log"):
            plain, _ = _submit_and_wait(service, self.temp, "exec", ("/bin/sh", "-c", self.PRINT_ENV),
                                        40, label="plain")
            wordpress, _ = _submit_and_wait(service, self.temp, "wordpress-exec",
                                            ("/bin/sh", "-c", self.PRINT_ENV), 40, label="wp")
        self.assertEqual(service.read_output(plain)["data"], "||")
        deadline, receipt, scope = service.read_output(wordpress)["data"].split("|")
        self.assertTrue(started + 35 <= float(deadline) <= time.time() + 40, deadline)
        self.assertTrue(receipt.endswith("exec-container.json"), receipt)
        self.assertEqual(scope, exec_reaper.registry_id(repository, create=False))
        self.assertRegex(scope, r"^[0-9a-f]{32}$")

    def test_the_supervisor_sweeps_only_when_the_job_ends(self):
        from sandbox.jobs import exec_reaper
        repository, _service, _job_id, state = self._receipt_job(
            {"state": "finished", "outcome": "completed", "exit_code": 0, "output_complete": True}, 0)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        self.assertIs(json.loads(state["result_json"])["owned_work_stopped"], False)
        sweeps = _sweeps(self.temp, exec_reaper.registry_id(repository), at_least=1)
        self.assertEqual(len(sweeps), 1, _docker_log(self.temp))

    def test_an_exec_job_whose_create_never_reported_ends_normally(self):
        # The child said it was starting and exited: no outcome, no ID. The
        # job ends with the child's status and frees its lease at once.
        repository, _service, job_id, state = self._receipt_job({"state": "starting"}, 0)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))

    def test_each_streams_truncation_reaches_the_durable_result(self):
        _repository, _service, _job_id, state = self._receipt_job(
            {"state": "finished", "outcome": "completed", "exit_code": 0, "output_complete": False,
             "stdout_truncated": True, "stderr_truncated": False}, 0)
        result = json.loads(state["result_json"])
        self.assertEqual((result.get("stdout_truncated"), result.get("stderr_truncated")),
                         (True, False), state)
        self.assertEqual(state["output_completeness"], "partial")

    def test_the_receipt_carries_incomplete_output_into_the_job_status(self):
        _r, _s, _j, partial = self._receipt_job({"outcome": "completed", "exit_code": 0,
                                                 "output_complete": False}, 0)
        _r, _s, _j, complete = self._receipt_job({"outcome": "completed", "exit_code": 0,
                                                  "output_complete": True}, 0)
        self.assertEqual((partial["output_completeness"], complete["output_completeness"]),
                         ("partial", "complete"))

    def test_a_deadline_stop_is_timed_out_but_an_argv_exit_124_is_failed(self):
        _, _, _, stopped = self._receipt_job({"outcome": "deadline_exceeded", "exit_code": 124}, 124)
        repository, _, job_id, own = self._receipt_job({"outcome": "completed", "exit_code": 124}, 124)
        self.assertEqual((stopped["lifecycle"], stopped["exit_code"]), ("timed_out", 124))
        self.assertEqual((own["lifecycle"], own["exit_code"]), ("failed", 124))
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_supervisor_deadline_kill_records_exit_124(self):
        # The child ignores nothing here: the supervisor stops it at the job's
        # deadline with a signal, and the durable row still says 124.
        _repository, _service, _job_id, state = self._job(("/bin/sh", "-c", "sleep 60"), deadline=3)
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("timed_out", 124), state)

    def test_cancel_force_always_works(self):
        from sandbox.jobs import exec_reaper
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "log"):
            job_id = _submit(service, self.temp, "wordpress-exec", ("/bin/sh", "-c",
                             'printf "{}" > "$(dirname "$SANDBOX_DURABLE_EXEC_RECEIPT")/exec-service.json"; '
                             "trap '' TERM; sleep 60"), 120, label="cancel")
            end = time.monotonic() + 30
            while time.monotonic() < end and not (service.get(job_id).get("process") or {}).get("child_pid"):
                time.sleep(.1)
            cancelled = service.cancel(job_id, force=True)
            self.assertIn(cancelled["lifecycle"], {"cancelling", "cancelled"}, cancelled)
            state = _wait_terminal(service, job_id, wait=60)
        self.assertEqual(state["lifecycle"], "cancelled", state)
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))
        # The generated file the killed child left (it holds resolved
        # environment) is deleted when the job ends.
        self.assertFalse((Path(self.temp) / "jobs" / job_id / "exec-service.json").exists())
        # Swept when it ended.
        sweeps = _sweeps(self.temp, exec_reaper.registry_id(repository), at_least=1)
        self.assertEqual(len(sweeps), 1, _docker_log(self.temp))


class ReconcileCommandTests(unittest.TestCase):
    def test_job_reconcile_reports_its_own_inline_sweep(self):
        import argparse
        from sandbox.commands import jobs_runtime
        from sandbox.jobs import exec_reaper
        repository = object()
        service = SimpleNamespace(repository=repository,
                                  reconcile_startup=lambda limit: {"ok": True, "interrupted": []})
        swept = {"removed": ["d" * 64], "failed": [{"id": "e" * 64, "error": "busy"}], "kept": 0,
                 "ignored": 0, "error": "1 container(s) were not removed"}
        out = io.StringIO()
        with mock.patch.object(jobs_runtime, "durable_job_dependencies",
                               return_value={"job_service": service}) as dependencies, \
                mock.patch.object(exec_reaper, "sweep", return_value=swept) as sweep, \
                contextlib.redirect_stdout(out):
            jobs_runtime.cmd_job_reconcile(None, argparse.Namespace(
                remote=None, limit=5, json=True, job_id=None, exec_lease=False))
        # The detached startup sweep is skipped: the one reported ran here.
        dependencies.assert_called_once_with(exec_startup_sweep=False)
        sweep.assert_called_once_with(repository)
        result = json.loads(out.getvalue())
        self.assertEqual(result["exec_containers_removed"], ["d" * 64])
        self.assertEqual(result["exec_sweep_failures"], [{"id": "e" * 64, "error": "busy"}])
        self.assertEqual(result["exec_sweep_error"], "1 container(s) were not removed")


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


class ExecReaperTests(unittest.TestCase):
    """The label sweep, against the fake docker and a real registry."""

    def setUp(self):
        import sandbox.core._docker as docker
        from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.repository, service, self.running = _accepted_job(self.temp, label="one")
        self.addCleanup(self.repository.close)
        self.ended = service.submit(JobSubmission(
            "wordpress-exec", self.temp, "p", "local", "two", ("true",), 60,
            SourceIdentity("source")))["job_id"]
        self.repository.transition(self.ended, Lifecycle.RUNNING)
        self.repository.transition(self.ended, Lifecycle.SUCCEEDED, exit_code=0)
        from sandbox.jobs import exec_reaper
        self.registry = exec_reaper.registry_id(self.repository)
        self.state, on_path = _fake_docker(self.temp)
        for fixture in (on_path, mock.patch.object(docker, "_require_local_docker_runtime")):
            fixture.start()
            self.addCleanup(fixture.stop)

    def _container(self, labels, *, age=3600):
        name = uuid.uuid4().hex * 2
        folder = self.state / name
        folder.mkdir()
        (folder / "labels.json").write_text(json.dumps(labels))
        moment = time.time() - age
        (folder / "created").write_text(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(moment))
                                        + ".123456789Z")
        return name

    def _labels(self, job_id, registry=None):
        """The whole label set an exec create gives its container."""
        return {"sandbox.job": job_id, "sandbox.job.binding": NONCE,
                "sandbox.job.kind": "wordpress-exec",
                "sandbox.job.registry": registry or self.registry,
                "com.docker.compose.project": "sandbox-exec-" + job_id,
                "com.docker.compose.service": "exec", "com.docker.compose.oneoff": "False"}

    def _labelled(self, job_id, *, registry=None, **options):
        return self._container(self._labels(job_id, registry), **options)

    def _left(self):
        return {item.name for item in self.state.iterdir()}

    def test_the_registry_id_is_random_stored_once_and_not_the_path(self):
        from sandbox.jobs import exec_reaper
        from sandbox.jobs.registry import JobRepository
        self.assertRegex(self.registry, r"^[0-9a-f]{32}$")
        self.assertEqual(exec_reaper.registry_id(self.repository), self.registry)
        self.assertNotEqual(self.registry, hashlib_path(self.repository.path))
        other = JobRepository(Path(self.temp) / "other" / "registry.sqlite")
        self.addCleanup(other.close)
        self.assertIsNone(exec_reaper.registry_id(other, create=False))
        self.assertNotEqual(exec_reaper.registry_id(other), self.registry)

    def test_ended_and_unknown_jobs_lose_their_containers_and_nothing_else_does(self):
        from sandbox.jobs import exec_reaper
        ended = self._labelled(self.ended)
        unknown = self._labelled("f" * 32)
        running = self._labelled(self.running)
        unlabelled = self._container({})
        foreign = self._labelled(self.ended, registry="e" * 32)
        result = exec_reaper.sweep(self.repository)
        self.assertEqual(sorted(result["removed"]), sorted([ended, unknown]), result)
        self.assertIsNone(result["error"])
        self.assertEqual(self._left(), {running, unlabelled, foreign})
        # Safe to run again: nothing more goes.
        self.assertEqual(exec_reaper.sweep(self.repository)["removed"], [])
        self.assertEqual(self._left(), {running, unlabelled, foreign})

    def test_a_container_without_the_whole_exec_label_set_is_ignored(self):
        from sandbox.jobs import exec_reaper
        full = self._labels(self.ended)
        partial = {
            "registry label only": {"sandbox.job.registry": self.registry},
            "no kind": {key: value for key, value in full.items() if key != "sandbox.job.kind"},
            "another kind": {**full, "sandbox.job.kind": "runtime-exec"},
            "no nonce": {key: value for key, value in full.items() if key != "sandbox.job.binding"},
            "another Compose project": {**full, "com.docker.compose.project": "sandbox-wp-unit"},
            "another Compose service": {**full, "com.docker.compose.service": "wp"},
            "no Compose labels": {key: value for key, value in full.items()
                                  if not key.startswith("com.docker.compose.")},
        }
        names = {case: self._container(labels) for case, labels in partial.items()}
        result = exec_reaper.sweep(self.repository, grace_seconds=0, ended_job=self.ended)
        self.assertEqual(result["removed"], [], result)
        self.assertEqual(result["ignored"], len(partial), result)
        self.assertEqual(self._left(), set(names.values()))

    def test_a_registry_recreated_at_the_same_path_ignores_the_old_ones_containers(self):
        from sandbox.jobs import exec_reaper
        from sandbox.jobs.registry import JobRepository
        old = self._labelled(self.ended)
        path = self.repository.path
        self.repository.close()
        for leftover in path.parent.glob(path.name + "*"):
            leftover.unlink()
        recreated = JobRepository(path)
        self.addCleanup(recreated.close)
        self.assertNotEqual(exec_reaper.registry_id(recreated), self.registry)
        result = exec_reaper.sweep(recreated, grace_seconds=0)
        self.assertEqual((result["removed"], result["ignored"]), ([], 0), result)
        self.assertEqual(self._left(), {old})

    def test_a_young_container_waits_out_the_grace_unless_its_own_job_just_ended(self):
        from sandbox.jobs import exec_reaper
        young = self._labelled(self.ended, age=5)
        self.assertEqual(exec_reaper.sweep(self.repository)["removed"], [])
        self.assertEqual(exec_reaper.sweep(self.repository, grace_seconds=0)["removed"], [young])
        again = self._labelled(self.ended, age=5)
        other = self._labelled("f" * 32, age=5)
        result = exec_reaper.sweep(self.repository, ended_job=self.ended)
        self.assertEqual(result["removed"], [again], result)
        self.assertEqual(self._left(), {other})

    def test_a_running_jobs_container_is_kept_whatever_its_age(self):
        from sandbox.jobs import exec_reaper
        running = self._labelled(self.running, age=86400)
        result = exec_reaper.sweep(self.repository, grace_seconds=0, ended_job=self.running)
        self.assertEqual((result["removed"], result["kept"]), ([], 1))
        self.assertEqual(self._left(), {running})

    def test_docker_that_cannot_answer_is_an_error_not_an_exception(self):
        from sandbox.jobs import exec_reaper
        with mock.patch.dict(os.environ, {"PATH": str(Path(self.temp) / "nowhere")}):
            result = exec_reaper.sweep(self.repository)
        self.assertEqual(result["removed"], [])
        self.assertTrue(result["error"])
        with mock.patch("sandbox.core._docker._require_local_docker_runtime",
                        side_effect=SystemExit("remote-only controller")):
            self.assertTrue(exec_reaper.sweep(self.repository)["error"])

    def test_each_failed_removal_is_reported_with_its_error_and_retried(self):
        from sandbox.jobs import exec_reaper
        ended = self._labelled(self.ended)
        with mock.patch.dict(os.environ, {"FAKE_DOCKER_RM_FAILS": "1"}):
            result = exec_reaper.reconcile_into({"ok": True}, self.repository)
        self.assertEqual(result["exec_containers_removed"], [])
        self.assertEqual([item["id"] for item in result["exec_sweep_failures"]], [ended], result)
        self.assertIn("already in progress", result["exec_sweep_failures"][0]["error"])
        self.assertIn("not removed", result["exec_sweep_error"])
        # The next eligible sweep retries it.
        self.assertEqual(exec_reaper.reconcile_into({}, self.repository)["exec_containers_removed"],
                         [ended])

    def test_a_sweep_that_raised_is_still_reported(self):
        from sandbox.jobs import exec_reaper
        with mock.patch.object(exec_reaper, "sweep", side_effect=RuntimeError("boom")):
            result = exec_reaper.reconcile_into({"ok": True}, self.repository)
        self.assertEqual((result["exec_containers_removed"], result["exec_sweep_error"]), ([], "boom"))

    def test_the_startup_sweep_is_claimed_once_a_minute_and_runs_detached(self):
        import fcntl
        from sandbox.jobs import exec_reaper
        stamp = Path(self.repository.path).parent / exec_reaper.STAMP_NAME
        with (mock.patch.object(exec_reaper.subprocess, "Popen") as popen,
              mock.patch.object(exec_reaper.time, "time", return_value=200.00075)):
            self.assertTrue(exec_reaper.startup_sweep(self.repository))
            self.assertFalse(exec_reaper.startup_sweep(self.repository))
            # A claim older than a minute is claimed again, but never while
            # another process holds the stamp's lock.
            stamp.write_text(f"{time.time() - 120:.3f}\n")
            with open(stamp) as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertFalse(exec_reaper.startup_sweep(self.repository))
            self.assertTrue(exec_reaper.startup_sweep(self.repository))
        self.assertEqual(popen.call_count, 2)
        argv, options = popen.call_args.args[0], popen.call_args.kwargs
        self.assertEqual(argv[-1], str(self.repository.path))
        self.assertIs(options["start_new_session"], True)
        self.assertEqual(options["stdout"], subprocess.DEVNULL)

    def test_no_startup_sweep_where_no_exec_job_ran(self):
        from sandbox.jobs import exec_reaper
        from sandbox.jobs.registry import JobRepository
        empty = JobRepository(Path(self.temp) / "empty" / "registry.sqlite")
        self.addCleanup(empty.close)
        with mock.patch.object(exec_reaper.subprocess, "Popen") as popen:
            self.assertFalse(exec_reaper.startup_sweep(empty))
        popen.assert_not_called()

    def test_the_detached_startup_sweep_removes_ended_jobs_containers(self):
        from contextlib import closing
        import sqlite3
        from sandbox.jobs import exec_reaper
        ended = self._labelled(self.ended)
        running = self._labelled(self.running)
        with closing(sqlite3.connect(self.repository.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(exec_reaper.main([str(self.repository.path)]), 0)
        self.assertEqual(self._left(), {running})
        self.assertNotIn(ended, self._left())

    def test_failure_record_blocked_by_sqlite_removes_only_the_stopped_jobs_container(self):
        from contextlib import closing
        import sqlite3
        from sandbox.jobs import supervisor

        own = self._labelled(self.running)
        foreign = self._labelled(self.running, registry="f" * 32)
        neighbor = self._labelled(self.ended)
        command = mock.Mock()
        self.repository.connection.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.repository.path, isolation_level=None)) as writer, \
                mock.patch.object(supervisor, "_stop_failed_child", side_effect=[False, True]):
            writer.execute("BEGIN IMMEDIATE")
            for stopped in (False, True):
                with self.subTest(stopped=stopped), self.assertRaises(sqlite3.OperationalError) as locked:
                    supervisor._finalize_failure(
                        command, {"job_id": self.running}, self.repository,
                        reason="supervisor_error", completeness="partial", detail={},
                        exec_job=True, exec_registry_id=self.registry)
                self.assertEqual(locked.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertEqual(own not in self._left(), stopped)

        self.assertEqual(self.repository.get(self.running)["lifecycle"], "running")
        self.assertNotIn(own, self._left())
        self.assertEqual(self._left(), {foreign, neighbor})

    def test_global_reconcile_reports_what_the_sweep_removed(self):
        from sandbox.jobs import exec_reaper
        ended = self._labelled(self.ended)
        result = exec_reaper.reconcile_into({"ok": True}, self.repository)
        self.assertEqual(result["exec_containers_removed"], [ended])
        self.assertNotIn("exec_sweep_failures", result)

    def test_the_jobs_lifecycle_is_read_once_and_read_only(self):
        from sandbox.jobs import exec_reaper
        path = self.repository.path
        self.assertEqual(exec_reaper.job_lifecycle(path, self.running), "running")
        self.assertEqual(exec_reaper.job_lifecycle(path, self.ended), "succeeded")
        self.assertIsNone(exec_reaper.job_lifecycle(path, "f" * 32))
        self.assertIsNone(exec_reaper.job_lifecycle(Path(self.temp) / "missing.sqlite", self.running))
        self.assertFalse((Path(self.temp) / "missing.sqlite").exists())

    def test_docker_created_times_are_read_with_nanoseconds_and_zones(self):
        from datetime import datetime, timezone
        from sandbox.jobs import exec_reaper
        moment = datetime(2027, 1, 15, 8, 0, 0, 123456, tzinfo=timezone.utc).timestamp()
        for text in ("2027-01-15T08:00:00.123456789Z", "2027-01-15T09:00:00.123456+01:00"):
            with self.subTest(text=text):
                self.assertAlmostEqual(exec_reaper._age_seconds(text, moment + 30), 30, places=3)
        for text in ("", "garbage", "2027-01-15T08:00:00"):
            with self.subTest(text=text):
                self.assertIsNone(exec_reaper._age_seconds(text, moment))


def hashlib_path(path):
    """The old path-derived label value, which the registry ID must not be."""
    import hashlib
    return hashlib.sha256(os.path.realpath(str(path)).encode()).hexdigest()[:24]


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
                    _docker_on_path(temp, "log"), mock.patch("sys.stdout", out):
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
        with _docker_on_path(temp, "log"):
            end = time.monotonic() + 60
            while time.monotonic() < end and service.get(accepted[1])["lifecycle"] not in {
                    "succeeded", "failed"}:
                time.sleep(.2)
        self.assertEqual(service.get(accepted[1])["lifecycle"], "succeeded")

    def test_remote_and_host_local_exec_of_one_staged_instance_share_the_lock(self):
        from sandbox.jobs import exec_reaper
        workspace = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workspace, True)
        remote = {"project_root": workspace, "submission_json": json.dumps(
            {"argv": ["sh", "-lc", f"cd {workspace} && sb exec --local --in-instance -- true"]})}
        local = {"project_root": workspace, "submission_json": json.dumps({"argv": [
            "sb", "exec", "--local", "--in-instance", "--project-dir", workspace,
            "--instance", "x", "--label", "default", "--", "true"]})}
        self.assertEqual(exec_reaper.row_lock_key(remote), exec_reaper.row_lock_key(local))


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
# As `sb exec --in-instance` does: a failed command exits with its own code.
sys.exit(0 if result.ok else runtime._exec_exit_code(dict(result.data)))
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
            "    command: [\"sleep\", \"3600\"]\n")
        self.addCleanup(self._clean)
        self._stack("up", "-d")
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
        return _wait_terminal(service, job_id, wait)

    def _run(self, label, argv=("sleep", "300"), deadline=25, docker=None):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with (_docker_on_path(self.temp, docker) if docker else contextlib.nullcontext()):
            job_id = self._submit(service, argv, deadline, label)
            state = self._settled(service, job_id)
        receipt = json.loads((Path(self.temp) / "jobs" / job_id / "exec-container.json").read_text())
        return repository, service, job_id, state, receipt

    def _sweep(self, repository, **options):
        import sandbox.core._docker as docker
        from sandbox.jobs import exec_reaper
        with mock.patch.object(docker, "_require_local_docker_runtime"):
            return exec_reaper.sweep(repository, **options)

    def _running_container(self, job_id, wait=90):
        end = time.monotonic() + wait
        while time.monotonic() < end and not self._owned(job_id, running=True):
            time.sleep(.2)
        container = self._owned(job_id, running=True)
        self.assertTrue(container, "the exec container never started")
        return container

    def _result(self, service, job_id):
        return json.loads(service.read_output(job_id)["data"].strip().splitlines()[-1])

    def test_timed_out_exec_removes_its_container_and_spares_its_neighbour(self):
        repository, _service, job_id, state, receipt = self._run("normal")
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("timed_out", 124), state)
        self.assertEqual(receipt["outcome"], "deadline_exceeded")
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(self._listed(self.neighbour, running=True), self.neighbour)
        self.assertEqual(_leases(repository, job_id), 0)

    def test_a_container_a_failed_removal_left_is_removed_by_the_next_sweep(self):
        repository, _service, job_id, state, _receipt = self._run("fail-rm", docker="rm-fails")
        # The job ends with the command's outcome and frees its lease.
        self.assertEqual(state["lifecycle"], "timed_out", state)
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))
        left = self._owned(job_id)
        self.assertTrue(left, "removal was refused, so the container should still be there")
        result = self._sweep(repository)
        self.assertEqual(result["removed"], [], result)  # younger than the grace period
        result = self._sweep(repository, grace_seconds=0)
        self.assertEqual(result["removed"], left.split(), result)
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(self._listed(self.neighbour, running=True), self.neighbour)

    def test_a_create_that_lands_after_the_job_ended_is_removed_by_the_next_sweep(self):
        # The docker CLI is stopped at the deadline while a detached compose
        # process it started (its own session) has yet to create the container.
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        pid_file = Path(self.temp) / "docker-slow-create" / "slow-create.pid"
        self.addCleanup(_kill_quietly, pid_file)
        with _docker_on_path(self.temp, "slow-create"), mock.patch.dict(os.environ, {"SLOW_CREATE_DELAY": "15"}):
            # 25 s: the command gets 5 s after the 20 s cleanup reserve.
            job_id = self._submit(service, ("sleep", "300"), 25, "slow")
            state = self._settled(service, job_id)
        self.assertEqual(state["lifecycle"], "timed_out", state)
        self.assertEqual(_leases(repository, job_id), 0)
        self._late_container_is_swept(repository, job_id)

    def test_a_create_the_engine_registers_late_is_removed_by_the_next_sweep(self):
        # The create call returns at once; the engine registers the container
        # 8 s later, from no process of the job.
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with _docker_on_path(self.temp, "delayed"), mock.patch.dict(os.environ, {"DELAYED_IMAGE": self.image}):
            job_id = self._submit(service, ("sleep", "300"), 60, "delayed")
            state = self._settled(service, job_id)
        self.assertIn(state["lifecycle"], {"failed", "succeeded"}, state)
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))
        self._late_container_is_swept(repository, job_id)

    def _late_container_is_swept(self, repository, job_id):
        end = time.monotonic() + 60
        while time.monotonic() < end and not self._owned(job_id):
            time.sleep(.2)
        late = self._owned(job_id)
        self.assertTrue(late, "the late create never happened")
        self.assertEqual(self._sweep(repository)["removed"], [])  # within the grace period
        result = self._sweep(repository, grace_seconds=0)
        self.assertEqual(result["removed"], late.split(), result)
        self.assertEqual(self._owned(job_id), "")

    def test_the_sweep_keeps_a_running_jobs_container_and_unlabelled_ones(self):
        from sandbox.jobs import exec_reaper
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id = self._submit(service, ("sleep", "300"), 60, "kept")
        container = self._running_container(job_id)
        # Containers that carry this registry's ID but not the whole exec
        # label set, for an ended job: never the sweep's.
        registry = exec_reaper.registry_id(repository)
        ended = "f" * 32
        partial = {
            "registry-only": {"sandbox.job.registry": registry},
            "foreign-project": {"sandbox.job": ended, "sandbox.job.binding": "b" * 32,
                                "sandbox.job.kind": "wordpress-exec",
                                "sandbox.job.registry": registry,
                                "com.docker.compose.project": "someone-else",
                                "com.docker.compose.service": "exec"},
        }
        for name, labels in partial.items():
            subprocess.run(["docker", "run", "-d", "--name", f"sandbox-exec-test-{name}-{self.tag}",
                            *[item for key, value in labels.items()
                              for item in ("--label", f"{key}={value}")],
                            "--entrypoint", "sleep", self.image, "600"],
                           check=True, capture_output=True, timeout=120)
        result = self._sweep(repository, grace_seconds=0)
        self.assertEqual(result["removed"], [], result)
        self.assertEqual(result["ignored"], len(partial), result)
        for name in partial:
            self.assertTrue(self._listed(f"sandbox-exec-test-{name}-{self.tag}", running=True), name)
        self.assertEqual(self._owned(job_id, running=True), container)
        self.assertEqual(self._listed(self.neighbour, running=True), self.neighbour)
        state = self._settled(service, job_id)
        self.assertEqual(state["lifecycle"], "timed_out", state)
        self.assertEqual(self._owned(job_id), "")

    def test_cancel_force_ends_the_job_and_its_container_goes(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id = self._submit(service, ("sleep", "300"), 120, "cancel")
        self._running_container(job_id)
        service.cancel(job_id, force=True)
        state = self._settled(service, job_id, wait=60)
        self.assertEqual(state["lifecycle"], "cancelled", state)
        self.assertEqual(_leases(repository, job_id), 0)
        # A forced cancel kills the child before it can remove its container;
        # the supervisor's end sweep, right after the job ends, removes it.
        end = time.monotonic() + 30
        while time.monotonic() < end and self._owned(job_id):
            time.sleep(.2)
        self.assertEqual(self._owned(job_id), "")

    def test_a_killed_supervisor_and_child_leave_a_container_the_reconcile_sweep_removes(self):
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        job_id = self._submit(service, ("sleep", "300"), 240, "crash")
        container = self._running_container(job_id)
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
        self.assertEqual(self._owned(job_id, running=True), container)
        # Reconcile ends the lost job and frees its lease; the sweep it runs
        # (sb job-reconcile) then removes the container.
        service.reconcile_startup()
        self.assertEqual(repository.get(job_id)["lifecycle"], "interrupted")
        self.assertEqual(_leases(repository, job_id), 0)
        import sandbox.core._docker as docker
        from sandbox.jobs import exec_reaper
        with mock.patch.object(docker, "_require_local_docker_runtime"):
            result = exec_reaper.reconcile_into({"ok": True}, repository, grace_seconds=0)
        self.assertEqual(result["exec_containers_removed"], [container], result)
        self.assertEqual(self._owned(job_id), "")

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
        self._sweep(repository, grace_seconds=0)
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
        container = self._running_container(job_id, wait=60)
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

    def test_stack_convergence_and_exec_leave_each_others_containers_alone(self):
        # A real orphan: a service the stack had, then dropped from its file.
        declared = self.compose_file.read_text()
        self.compose_file.write_text(declared + f"  extra:\n    image: {self.image}\n"
                                                "    command: [\"true\"]\n")
        self._stack("up", "-d")
        self.compose_file.write_text(declared)
        orphan = f"{self.project}-extra-1"
        self.assertEqual(self._listed(orphan), orphan)
        repository, service = _real_service(self.temp, scheduler=True)
        self.addCleanup(repository.close)
        with mock.patch.dict(os.environ, {"COMPOSE_REMOVE_ORPHANS": "1"}):
            job_id = self._submit(service, ("sleep", "300"), 60, "orphans")
            running = self._running_container(job_id, wait=60)
            # The exec create did not remove the stack's orphan.
            self.assertEqual(self._listed(orphan), orphan)
            # `sb up` converges the stack with --remove-orphans: the stack's
            # orphan goes, the exec container stays.
            self._stack("up", "-d", "--remove-orphans")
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
            f"    image: {self.image}\n    command: [\"sleep\", \"3600\"]\n"
            "    environment:\n      PRICE: \"cost$$5\"\n"
            "    volumes:\n"
            f"      - \"{str(folder).replace('$', '$$')}:/data\"\n")
        self._stack("up", "-d")
        _repository, service, job_id, state, _receipt = self._run(
            "dollar", ("sh", "-c", 'printf "%s|%s|%s" "$PRICE" "$(cat /data/marker)" "$0"', "cost$5"),
            deadline=60)
        self.assertEqual(state["lifecycle"], "succeeded", state)
        self.assertEqual(self._result(service, job_id)["stdout"], "cost$5|bind-ok|cost$5")

    def test_a_failed_command_keeps_its_exit_code(self):
        repository, service, job_id, state, receipt = self._run(
            "exit-23", ("sh", "-c", "echo out; echo err >&2; exit 23"), deadline=60)
        result = self._result(service, job_id)
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("failed", 23), state)
        self.assertEqual((result["ok"], result["exit_code"]), (False, 23))
        self.assertEqual((result["stdout"], result["stderr"]), ("out\n", "err\n"))
        self.assertTrue(receipt["output_complete"])
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)

    def test_exec_before_the_stack_is_up_is_refused_and_releases(self):
        # `sb down` (or no `sb up` yet): the stack's network does not exist.
        self._stack("down")
        repository, service, job_id, state, receipt = self._run("not-up", ("true",), deadline=60)
        result = self._result(service, job_id)
        self.assertEqual(result["reason"]["code"], "wordpress_exec_stack_not_up", result)
        self.assertIn("sb up", result["stderr"])
        self.assertEqual(receipt["outcome"], "refused")
        self.assertIn(state["lifecycle"], {"succeeded", "failed"}, state)
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))
        self.assertEqual(self._owned(job_id), "")

    def test_exec_on_a_stopped_stack_is_refused_and_releases(self):
        # `sb stop`: the networks and volumes exist, the wp container does not run.
        self._stack("stop")
        repository, service, job_id, state, receipt = self._run("stopped", ("true",), deadline=60)
        result = self._result(service, job_id)
        self.assertEqual(result["reason"]["code"], "wordpress_exec_stack_not_up", result)
        self.assertIn("wp service is not running", result["stderr"])
        self.assertEqual(receipt["outcome"], "refused")
        self.assertEqual((_fences(repository, job_id), _leases(repository, job_id)), (0, 0))
        self.assertEqual(self._owned(job_id), "")

    def test_a_url_fragment_and_a_token_shaped_value_pass_the_read_back(self):
        token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"
        self.compose_file.write_text(
            "services:\n  wp:\n"
            f"    image: {self.image}\n    command: [\"sleep\", \"3600\"]\n"
            f"    environment:\n      TOKEN: \"{token}\"\n")
        self._stack("up", "-d")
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
            f"    image: {self.image}\n    command: [\"sleep\", \"3600\"]\n"
            "    volumes_from: [\"db:ro\"]\n"
            "  db:\n"
            f"    image: {self.image}\n    command: [\"sleep\", \"600\"]\n")
        self._stack("up", "-d")
        repository, service, job_id, _state, receipt = self._run("shape", ("true",), deadline=60)
        result = self._result(service, job_id)
        self.assertEqual(result["reason"]["code"], "wordpress_exec_unsupported_service_shape", result)
        self.assertIn("volumes_from", result["reason"]["detail"])
        self.assertEqual(receipt["outcome"], "refused")
        self.assertEqual(self._owned(job_id), "")
        self.assertEqual(_leases(repository, job_id), 0)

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
        self.assertEqual(_leases(repository, job_id), 0)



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
        import socket
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with mock.patch.object(docker, "RUNTIME_DIR", runtime_dir):
            service = docker._web_apache("exec-parity", {"wordpress_image": image,
                                                         "wordpress_port": port}, plugins)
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
        # `sb up` has run: the stack's networks exist and its wp container
        # runs (exec refuses a stack whose wp is not running).
        subprocess.run(["docker", "compose", "-p", project, "-f", str(compose_file), "up", "--no-start"],
                       check=True, capture_output=True, timeout=300)
        subprocess.run(["docker", "compose", "-p", project, "-f", str(compose_file), "up", "-d",
                        "--no-deps", "wp"], check=True, capture_output=True, timeout=300)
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

    def test_the_shell_exit_follows_the_same_rule_as_json_ok(self):
        for state in ({"lifecycle": "succeeded", "exit_code": None},
                      {"lifecycle": "succeeded", "exit_code": False}):
            with self.subTest(state=state):
                code, _out, err = self._run(as_json=False, state=state)
                self.assertEqual(code, 1)
                self.assertIn("succeeded (exit=", err)
        code, _out, _err = self._run(as_json=False, state={"lifecycle": "succeeded", "exit_code": 0})
        self.assertIsNone(code)

    def test_deadline_expiry_exits_124_and_signals_exit_128_plus_n(self):
        for state, expected in (({"lifecycle": "timed_out", "exit_code": -15}, 124),
                                ({"lifecycle": "timed_out", "exit_code": 137}, 124),
                                ({"lifecycle": "failed", "exit_code": -9}, 137)):
            with self.subTest(state=state):
                code, _out, _err = self._run(as_json=False, state=state)
                self.assertEqual(code, expected)


class ExecOkTests(unittest.TestCase):
    """One success rule for exec, local and remote: succeeded with integer exit code 0."""

    def test_the_rule(self):
        for state, ok in (({"lifecycle": "succeeded", "exit_code": 0}, True),
                          ({"lifecycle": "succeeded", "exit_code": None}, False),
                          ({"lifecycle": "succeeded", "exit_code": False}, False),
                          ({"lifecycle": "succeeded", "exit_code": "0"}, False),
                          ({"lifecycle": "failed", "exit_code": 23}, False),
                          ({"lifecycle": "failed", "exit_code": 0}, False),
                          ({"lifecycle": "cancelling", "exit_code": 0}, False)):
            with self.subTest(state=state):
                self.assertIs(runtime._job_ok(state), ok)

    def _follow(self, state):
        job = "e" * 32

        class Transport:
            def status(self, _remote, job_id, timeout, budget_seconds):
                return {"ok": True, "job_id": job_id, **state}

            def read_output(self, _remote, job_id, **_kwargs):
                return {"ok": True, "job_id": job_id, "data": "out\n", "cursor": "abc",
                        "has_more": False}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                runtime._follow_remote_exec(Transport(), "box", {"job_id": job}, job,
                                            SimpleNamespace(deadline_seconds=600), "default",
                                            as_json=True)
                code = None
            except SystemExit as exit_:
                code = exit_.code
        return code, json.loads(out.getvalue())

    def test_a_failed_remote_command_is_not_ok_and_keeps_its_exit_code(self):
        code, payload = self._follow({"lifecycle": "failed", "exit_code": 23})
        self.assertEqual(code, 23)
        self.assertIs(payload["ok"], False)
        code, payload = self._follow({"lifecycle": "succeeded", "exit_code": 0})
        self.assertIsNone(code)
        self.assertIs(payload["ok"], True)



if __name__ == "__main__":
    unittest.main()
