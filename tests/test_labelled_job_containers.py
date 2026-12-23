"""A job's labelled containers go when the job ends, and nothing else does."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox import core
from sandbox.application.job_service import JobService
from sandbox.jobs import exec_reaper, labelled_containers, supervisor
from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage


class LabelledJobContainerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repository = JobRepository(Path(self.temp.name) / "registry.sqlite")
        self.addCleanup(self.repository.close)
        self.descriptors = []
        self.service = JobService(self.repository, JobStorage(self.temp.name, free_disk_reserve=0),
                                  None, launcher=self.descriptors.append)
        self.containers = {}
        for fixture in (mock.patch.object(core, "exec_docker", self.docker),
                        mock.patch.object(core, "exec_remove_containers", self.remove)):
            fixture.start()
            self.addCleanup(fixture.stop)

    def docker(self, *args, **_options):
        """``docker ps`` over ``self.containers`` (ID to label value or None)."""
        self.assertEqual(args[:3], ("ps", "-a", "--no-trunc"))
        _name, _key, value = (args[args.index("--filter") + 1] + "=").split("=")[:3]
        rows = [f"{name}\t{owner}" for name, owner in self.containers.items()
                if owner is not None and value in ("", owner)]
        return SimpleNamespace(returncode=0, termination_reason=None, stdout="\n".join(rows))

    def remove(self, names, **_options):
        for name in names:
            del self.containers[name]
        return {"removed": list(names), "failed": []}

    def submit(self, *argv, seconds=20, label="default"):
        return self.service.submit(JobSubmission(
            "test", self.temp.name, "p", "local", label, argv, seconds, SourceIdentity("s")))["job_id"]

    def test_an_ended_job_loses_its_own_containers_only(self):
        for argv, seconds, lifecycle in ((("/bin/sh", "-c", "exit 3"), 20, "failed"),
                                         (("/bin/sleep", "30"), 1, "timed_out")):
            with self.subTest(lifecycle=lifecycle):
                job = self.submit(*argv, seconds=seconds, label=lifecycle)
                self.containers = {"mine": job, "other": "f" * 32, "plain": None}
                supervisor.main([str(self.descriptors[-1])])
                self.assertEqual(self.repository.get(job)["lifecycle"], lifecycle)
                self.assertEqual(set(self.containers), {"other", "plain"})

    def test_reconcile_removes_those_of_ended_jobs_it_knows(self):
        ended, running = self.submit("true", label="a"), self.submit("true", label="b")
        self.repository.transition(ended, Lifecycle.RUNNING)
        self.repository.transition(ended, Lifecycle.SUCCEEDED, exit_code=0)
        self.repository.transition(running, Lifecycle.RUNNING)
        self.containers = {"ended": ended, "running": running, "unknown": "f" * 32}
        result = exec_reaper.reconcile_into({}, self.repository)
        self.assertEqual(result["exec_containers_removed"], ["ended"])
        self.assertEqual(set(self.containers), {"running", "unknown"})

    def test_no_answer_from_docker_never_raises(self):
        with mock.patch.object(core, "exec_docker", side_effect=SystemExit("remote-only")):
            self.assertEqual(labelled_containers.remove_for_job("a" * 32)["error"], "remote-only")
        with mock.patch.object(core, "exec_docker", return_value=None):
            self.assertEqual(labelled_containers.remove_for_job("a" * 32)["error"], "Docker did not answer")


if __name__ == "__main__":
    unittest.main()
