"""Disposable container teardown must not leak anonymous volumes.

`docker rm -f` without `-v` leaves every anonymous volume the container
declared behind as a dangling volume. Generic Compose destroy keeps project
volumes (spec 021, Decision 6), so it removes only anonymous ones with
`compose rm -v` and still never passes `-v` to `down`.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, patch

from sandbox.commands import jobs
from sandbox.runtimes.base import OperationRequest, RuntimeDependencies
from sandbox.runtimes.compose import ComposeAdapter
from sandbox.server_config.gateway import LocalDockerServerConfigGateway
from sandbox.server_config.models import ServerType
from sandbox.services.process import ProcessResult
from tests.test_generic_compose import _Http, _Ports, _Process, _Registry


class _FailingRmProcess(_Process):
    def run(self, argv, **kwargs):
        if "rm" in argv:
            self.calls.append((tuple(argv), kwargs.get("cwd"), kwargs.get("timeout")))
            return ProcessResult(tuple(argv), 1, "", "rm failed")
        return super().run(argv, **kwargs)


def _adapter(root, process):
    descriptor = {
        "root": str(root), "kind": "compose", "compose_file": str(root / "compose.yaml"),
        "service": "web", "internal_port": 80, "health_path": "/healthz",
        "display_name": root.name, "label": "default", "framework": "laravel",
    }
    registry = _Registry(root, descriptor)
    deps = RuntimeDependencies(process=process, http=_Http(), ports=_Ports(), paths=object(),
                               proxy=object(), registry=registry)
    return ComposeAdapter(deps, registry, timeout=2)


class GenericComposeDestroyTests(unittest.TestCase):
    def setUp(self):
        ranges = patch("sandbox.remote_network.runtime.default_runtime", return_value=None)
        ranges.start()
        self.addCleanup(ranges.stop)

    def _destroy(self, *, rm_fails=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services: {web: {image: nginx}}\n")
            process = _FailingRmProcess() if rm_fails else _Process()
            adapter = _adapter(root, process)
            adapter.invoke(OperationRequest(str(root), "ensure"))
            start = len(process.calls)
            result = adapter.invoke(OperationRequest(str(root), "destroy"))
            return result, [list(call[0]) for call in process.calls[start:]]

    def test_destroy_removes_anonymous_volumes_and_keeps_project_volumes(self):
        result, calls = self._destroy()
        self.assertTrue(result.ok)
        rm = [c for c in calls if "rm" in c]
        down = [c for c in calls if "down" in c]
        self.assertEqual(len(rm), 1)
        self.assertEqual(rm[0][-4:], ["rm", "--stop", "--force", "-v"])
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0][-1], "down")
        self.assertNotIn("-v", down[0][down[0].index("down"):])
        self.assertNotIn("--volumes", down[0])
        self.assertLess(calls.index(rm[0]), calls.index(down[0]))

    def test_destroy_still_runs_down_when_anonymous_volume_removal_fails(self):
        result, calls = self._destroy(rm_fails=True)
        self.assertTrue(result.ok)
        self.assertTrue(any(c[-1] == "down" for c in calls))


class JobContainerTeardownTests(unittest.TestCase):
    def test_remove_docker_job_container_removes_anonymous_volumes(self):
        with patch.object(jobs.subprocess, "run") as run:
            jobs._remove_docker_job_container("unit", "a" * 16)
        self.assertEqual(run.call_args.args[0],
                         ["docker", "rm", "-f", "-v", jobs._job_name("unit", "a" * 16)])

    def test_supervisor_cleanup_removes_anonymous_volumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("sandbox.remote_network.runtime.default_runtime", return_value=None), \
                    patch.object(jobs, "wp_dir", return_value=root), \
                    patch.object(jobs, "_is_herd_instance", return_value=False), \
                    patch.object(jobs.secrets, "token_hex", return_value="2" * 16), \
                    patch.object(jobs, "project_name", return_value="sandbox-unit"), \
                    patch.object(jobs, "compose_file", return_value=root / "unit.yml"), \
                    patch.object(jobs.subprocess, "Popen",
                                 return_value=SimpleNamespace(pid=5252)) as popen:
                jobs.launch_job("unit", ["eval", "sleep(30);"])
        launched = popen.call_args.args[0]
        self.assertEqual(launched[:3], ["sh", "-c", ANY])
        self.assertIn('docker rm -f -v -- "$container_name"', launched[2])
        self.assertNotIn('docker rm -f -- ', launched[2])


class LiteSpeedValidationTeardownTests(unittest.TestCase):
    def _gateway(self):
        return LocalDockerServerConfigGateway(
            instance_name="unit", server_type=ServerType.LITESPEED,
            incarnation_id="inc-1", server_config_root="/nonexistent")

    def test_cleanup_validation_container_removes_anonymous_volumes(self):
        gateway = self._gateway()
        gateway._validation_container_id = "cid123"
        with patch("sandbox.server_config.gateway.subprocess.run") as run:
            gateway.cleanup_validation_container()
        self.assertEqual(run.call_args.args[0], ["docker", "rm", "-f", "-v", "cid123"])
        self.assertIsNone(gateway._validation_container_id)

    def test_validation_run_removes_anonymous_volumes(self):
        gateway = self._gateway()
        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            stdout = "cid456\n" if argv[:3] == ["docker", "run", "-d"] else ""
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        with patch.object(gateway, "observe_runtime"), \
                patch("sandbox.server_config.gateway.time.sleep"), \
                patch("sandbox.server_config.gateway.subprocess.run", side_effect=fake_run):
            try:
                gateway.create_validation_container("sha256:" + "1" * 64)
            except Exception:  # evidence assembly is out of scope here
                pass
        self.assertIn(["docker", "rm", "-f", "-v", "cid456"], calls)
        self.assertFalse(any(c[:3] == ["docker", "rm", "-f"] and "-v" not in c for c in calls))


if __name__ == "__main__":
    unittest.main()
