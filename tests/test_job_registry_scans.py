"""Opening the job services must not read every finished job (65,000 on a busy host)."""
import re
import sqlite3
import unittest

from sandbox.jobs.exec_reaper import _ran_exec_jobs
from sandbox.jobs.registry import JobRepository
from tests.test_job_queue_fifo import HostCase


class RegistryScanTests(HostCase):
    def test_start_status_and_reconcile_read_the_jobs_table_by_index(self):
        statements = []
        connection = self.host.repo.connection
        connection.set_trace_callback(statements.append)
        first = self.host.submit("w0")
        self.host.submit("wa")
        self.host.service.reconcile_startup()
        self.host.service.get(first)
        _ran_exec_jobs(self.host.repo)
        connection.set_trace_callback(None)
        reads = {statement for statement in statements
                 if statement.lstrip().upper().startswith("SELECT") and re.search(r"\bjobs\b", statement)}
        self.assertGreater(len(reads), 5)
        for statement in sorted(reads):
            plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + statement)]
            with self.subTest(statement=statement):
                self.assertFalse([step for step in plan
                                  if re.match(r"SCAN (jobs|j|p|c)\b(?!.* USING )", step)], plan)

    def test_newest_page_is_read_in_index_order_without_sorting_every_row(self):
        plan = " ".join(row[3] for row in self.host.repo.connection.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM jobs ORDER BY accepted_at DESC, job_id DESC LIMIT 200"))
        self.assertIn("jobs_accepted", plan)
        self.assertNotIn("TEMP B-TREE", plan)

    def test_registry_of_an_older_runtime_gets_the_indexes_and_keeps_its_version(self):
        path = self.host.repo.path
        version = self.host.repo.schema_version()
        job = self.host.submit("w0")
        with sqlite3.connect(path) as old:
            for name in ("jobs_accepted", "jobs_lifecycle", "jobs_kind"):
                old.execute("DROP INDEX " + name)
        old.close()
        reopened = JobRepository(path)
        self.addCleanup(reopened.close)
        names = {row[1] for row in reopened.connection.execute("PRAGMA index_list(jobs)")}
        self.assertLessEqual({"jobs_accepted", "jobs_lifecycle", "jobs_kind"}, names)
        self.assertEqual(reopened.schema_version(), version)
        self.assertEqual(reopened.get(job)["job_id"], job)


if __name__ == "__main__":
    unittest.main()
