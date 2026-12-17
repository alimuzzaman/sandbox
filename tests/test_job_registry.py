import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path


def submission(request_id="request-1"):
    from sandbox.jobs.models import JobSubmission, SourceIdentity

    return JobSubmission(
        kind="test", project_root="/tmp/project", project_identity="project-1",
        target_kind="local", workspace_label="default", argv=("python", "-V"),
        deadline_seconds=60, request_id=request_id,
        source=SourceIdentity("sha256:source"),
    )


class JobRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "registry.sqlite3"
        self.repositories = []

    def tearDown(self):
        for repository in self.repositories:
            repository.close()
        self.temp.cleanup()

    def repository(self):
        from sandbox.jobs.registry import JobRepository
        repository = JobRepository(self.path)
        self.repositories.append(repository)
        return repository

    def test_schema_uses_wal_foreign_keys_and_version(self):
        repo = self.repository()
        self.assertEqual(repo.schema_version(), 7)
        self.assertEqual(repo.connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(repo.connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        names = {row[0] for row in repo.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        self.assertTrue({"jobs", "process_identities", "heartbeats", "workspace_leases",
                         "output_streams", "job_events", "metrics_index", "artifacts",
                         "compatibility_differences"}.issubset(names))

    def test_retention_prunes_a_cleaned_jobs_output_rows_but_keeps_other_events(self):
        repo = self.repository()
        row, _ = repo.accept(submission("request-prune"))
        job_id = row["job_id"]
        repo.append_event(job_id, "lease", {"kept": True})
        for index in range(5):
            repo.append_event(job_id, "output", {"sequence": index})
        other, _ = repo.accept(submission("request-other"))
        repo.append_event(other["job_id"], "output", {"sequence": 0})
        repo.append_event(other["job_id"], "output", {"sequence": 1})
        repo.mark_retained_metadata_unavailable(job_id, logs=True)
        kinds = [tuple(item) for item in repo.connection.execute(
            "SELECT kind, sequence FROM job_events WHERE job_id=? ORDER BY sequence", (job_id,))]
        newest = max(sequence for _, sequence in kinds)
        self.assertIn("lease", [kind for kind, _ in kinds])
        self.assertEqual([item for item in kinds if item[0] == "output"], [("output", newest)])
        self.assertEqual(repo.append_event(job_id, "after", {}), newest + 1)
        self.assertEqual(repo.connection.execute(
            "SELECT COUNT(*) FROM job_events WHERE job_id=? AND kind='output'", (other["job_id"],)).fetchone()[0], 2)
        repo.mark_retained_metadata_unavailable(job_id, artifacts=True)  # no logs: nothing pruned
        self.assertEqual(len(list(repo.connection.execute(
            "SELECT 1 FROM job_events WHERE job_id=?", (job_id,)))), len(kinds) + 1)

    def test_backfill_prunes_only_terminal_jobs_whose_logs_are_already_gone(self):
        from sandbox.jobs.models import Lifecycle
        repo = self.repository()

        def job(name, *, finished, available):
            row, _ = repo.accept(submission(name))
            for index in range(4):
                repo.append_event(row["job_id"], "output", {"sequence": index})
            repo.connection.execute(
                "INSERT INTO output_streams(job_id, stream, available, updated_at) VALUES(?,?,?,?)",
                (row["job_id"], "stdout", int(available), "2026-11-16T00:00:00Z"))
            if finished:
                repo.connection.execute("UPDATE jobs SET lifecycle=? WHERE job_id=?",
                                        (Lifecycle.SUCCEEDED.value, row["job_id"]))
            return row["job_id"]

        gone = job("backfill-gone", finished=True, available=False)
        kept_logs = job("backfill-logs", finished=True, available=True)
        running = job("backfill-running", finished=False, available=False)

        def outputs(job_id):
            return repo.connection.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=? AND kind='output'", (job_id,)).fetchone()[0]

        self.assertEqual(repo.prune_unavailable_output_events(limit=10), 1)
        self.assertEqual((outputs(gone), outputs(kept_logs), outputs(running)), (1, 4, 4))
        self.assertEqual(repo.prune_unavailable_output_events(limit=10), 0)

    def test_backfill_without_candidates_does_not_wait_for_the_registry_writer(self):
        from contextlib import closing

        repo = self.repository()
        repo.connection.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(repo.prune_unavailable_output_events(), 0)

    def test_accept_is_durable_and_idempotent(self):
        repo = self.repository()
        first, replay = repo.accept(submission())
        second, second_replay = repo.accept(submission())
        self.assertFalse(replay)
        self.assertTrue(second_replay)
        self.assertEqual(first["job_id"], second["job_id"])
        reopened = self.repository()
        self.assertEqual(reopened.get(first["job_id"])["lifecycle"], "accepted")

    def test_synchronized_generation_and_source_policy_are_durable(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        item = JobSubmission(
            kind="test", project_root="/tmp/project", project_identity="project-1",
            target_kind="remote", remote_name="remote", workspace_label="default",
            argv=("python", "-V"), deadline_seconds=60,
            source=SourceIdentity("sha256:source"),
            sync_relationship_id="rel_fixture", sync_generation_id="gen_fixture",
            source_access="managed_read_only", parallel_safe=True,
        )
        row, _ = repo.accept(item)
        self.assertEqual(row["sync_relationship_id"], "rel_fixture")
        self.assertEqual(row["sync_generation_id"], "gen_fixture")
        self.assertEqual(row["source_access"], "managed_read_only")
        snapshot = repo.submission_snapshot(row["job_id"])
        self.assertEqual(snapshot["sync_generation_id"], "gen_fixture")

    def test_credential_like_argv_is_refused_before_any_submission_persistence(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        item = JobSubmission(
            kind="test", project_root="/tmp/project", project_identity="project-1",
            target_kind="local", workspace_label="default",
            argv=("tool", "--api-key", "synthetic-candidate-value"),
            deadline_seconds=60, request_id="unsafe-request",
            source=SourceIdentity("sha256:source"),
        )

        with self.assertRaisesRegex(ValueError, "credential-like material"):
            repo.accept(item)
        self.assertEqual(repo.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_safe_url_argv_is_persisted_verbatim_while_credential_urls_are_refused(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        safe_url = "https://example.test/path?next=a%2Fb#safe-section"
        safe = JobSubmission(
            kind="test", project_root="/tmp/project", project_identity="project-1",
            target_kind="local", workspace_label="default", argv=("tool", safe_url),
            deadline_seconds=60, request_id="safe-url",
            source=SourceIdentity("sha256:source"),
        )
        row, _ = repo.accept(safe)
        self.assertEqual(repo.submission_snapshot(row["job_id"])["argv"], ["tool", safe_url])

        unsafe_urls = (
            "https://fixture-user:fixture-password@example.test/path",
            "https://example.test/path?token=fixture-value",
        )
        outcomes = []
        for index, unsafe_url in enumerate(unsafe_urls):
            item = JobSubmission(
                kind="test", project_root="/tmp/project", project_identity="project-1",
                target_kind="local", workspace_label="default", argv=("tool", unsafe_url),
                deadline_seconds=60, request_id=f"unsafe-url-{index}",
                source=SourceIdentity("sha256:source"),
            )
            try:
                repo.accept(item)
            except ValueError:
                outcomes.append(True)
            else:
                outcomes.append(False)
        self.assertTrue(all(outcomes))
        self.assertEqual(repo.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_active_only_filters_before_the_bounded_page(self):
        repo = self.repository()
        active, _ = repo.accept(submission("active-old"))
        terminal, _ = repo.accept(submission("terminal-new"))
        repo.transition(terminal["job_id"], "running")
        repo.transition(terminal["job_id"], "succeeded", exit_code=0)
        rows = repo.list(limit=1, active_only=True)
        self.assertEqual([item["job_id"] for item in rows], [active["job_id"]])

    def test_resource_index_exposes_exact_workspace_ownership_evidence(self):
        from sandbox.jobs.registry import read_resource_index

        repo = self.repository()
        workspace_id = "ws_" + "a" * 32
        row, _ = repo.accept(submission(), workspace_id=workspace_id)
        indexed = read_resource_index(self.path)["jobs"]
        self.assertEqual(len(indexed), 1)
        self.assertEqual(indexed[0]["job_id"], row["job_id"])
        self.assertEqual(indexed[0]["project_identity"], "project-1")
        self.assertEqual(indexed[0]["project_root"], "/tmp/project")
        self.assertEqual(indexed[0]["target_kind"], "local")
        self.assertIsNone(indexed[0]["remote_name"])
        self.assertEqual(indexed[0]["workspace_id"], workspace_id)

    def test_resource_index_reads_past_ten_thousand_jobs(self):
        # The reclaim probe refuses on a full page; 10,000 was reached in prod.
        import sqlite3
        from sandbox.jobs import registry

        repo = self.repository()
        row, _ = repo.accept(submission())
        connection = sqlite3.connect(self.path)
        columns = [item[1] for item in connection.execute("PRAGMA table_info(jobs)")]
        self.assertEqual(columns[0], "job_id")
        others = ", ".join(columns[1:])
        copied = ", ".join("NULL" if name == "request_id" else name for name in columns[1:])
        connection.executemany(
            f"INSERT INTO jobs (job_id, {others}) SELECT ?, {copied} FROM jobs WHERE job_id=?",
            [("%032x" % number, row["job_id"]) for number in range(1, 10_001)])
        connection.commit()
        connection.close()
        self.assertEqual(len(registry.read_resource_index(self.path)["jobs"]), 10_001)
        self.assertGreater(registry.RESOURCE_INDEX_LIMIT, 10_001)

    def test_heartbeat_updates_preserve_prior_observation_timestamps(self):
        repo = self.repository()
        row, _ = repo.accept(submission())
        repo.put_heartbeat(row["job_id"], supervisor_at="2026-01-01T00:00:00Z",
                           last_output_at="2026-01-01T00:00:00Z", health_evidence={"output": True})
        repo.put_heartbeat(row["job_id"], supervisor_at="2026-01-01T00:00:01Z",
                           last_metric_at="2026-01-01T00:00:01Z", health_evidence={"metric": True})
        heartbeat = repo.snapshot(row["job_id"])["heartbeat"]
        self.assertEqual(heartbeat["last_output_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(heartbeat["last_metric_at"], "2026-01-01T00:00:01Z")

    def test_canonical_submission_snapshot_round_trips_retry_policy_without_values(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        item = JobSubmission(
            kind="ci", project_root="/tmp/project", project_identity="project-1",
            target_kind="remote", remote_name="remote-1", workspace_label="ci-cell",
            workspace_mode="isolated", argv=("python", "-V"), cwd_relative="build",
            deadline_seconds=120, deadline_source="workflow", execution_profile="ci",
            output_profile="errors", stall_seconds=30, cancel_on_stall=True,
            cleanup_policy="on-success", request_id="snapshot-1", attempt=2,
            environment_keys=("CI_TOKEN", "NODE_ENV"), artifact_paths=("reports", "coverage.xml"),
            depends_on=("build",), failure_policy="continue",
            compatibility_differences=({
                "id": "act.safe-mode", "workflow": ".github/workflows/ci.yml",
                "location": "jobs.release.steps[0]", "severity": "notice",
                "accepted": True, "detail": "release step neutralized", "catalog_version": "1",
            },),
            source=SourceIdentity("sha256:source", "commit", "dirty"),
        )
        row, _ = repo.accept(item)
        snapshot = repo.submission_snapshot(row["job_id"])
        self.assertEqual(snapshot["artifact_paths"], ["reports", "coverage.xml"])
        self.assertEqual(snapshot["environment_keys"], ["CI_TOKEN", "NODE_ENV"])
        self.assertNotIn("environment", snapshot)
        self.assertEqual(snapshot["compatibility_differences"][0]["id"], "act.safe-mode")
        self.assertEqual(snapshot["source"]["dirty_digest"], "dirty")

    def test_submission_snapshot_accepts_multiline_tabbed_shell_argument(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        item = JobSubmission(
            kind="test", project_root="/tmp/project", project_identity="project-1",
            target_kind="local", workspace_label="default",
            argv=("sh", "-lc", "printf 'one\\ntwo\\tthree\\n'"),
            deadline_seconds=60, source=SourceIdentity("source"),
        )
        row, _ = repo.accept(item)
        self.assertEqual(repo.submission_snapshot(row["job_id"])["argv"][2], item.argv[2])

    def test_exact_legacy_request_replay_precedes_new_snapshot_validation(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        original, _ = repo.accept(submission("legacy-replay"))
        legacy = JobSubmission(
            kind="test", project_root="/tmp/project", project_identity="project-1",
            target_kind="local", workspace_label="default", argv=("python", "-V"),
            deadline_seconds=60, request_id="legacy-replay", source=SourceIdentity("sha256:source"),
            compatibility_differences=({"id": "act.legacy", "detail": "x" * 2_049},),
        )
        repo.connection.execute("UPDATE jobs SET request_digest=?, submission_json=NULL WHERE job_id=?",
                                (legacy.canonical_digest(), original["job_id"]))
        replayed, replay = repo.accept(legacy)
        self.assertTrue(replay)
        self.assertEqual(replayed["job_id"], original["job_id"])
        self.assertIsNone(repo.submission_snapshot(original["job_id"]))

    def test_default_sync_metadata_preserves_legacy_request_digest_and_replay(self):
        item = submission("legacy-digest")
        legacy_payload = item.as_dict()
        for field in (
                "sync_relationship_id", "sync_generation_id", "source_access",
                "parallel_safe", "materialization_source_root"):
            legacy_payload.pop(field)
        legacy_json = json.dumps(
            legacy_payload, sort_keys=True, separators=(",", ":"),
        )
        legacy_digest = hashlib.sha256(legacy_json.encode()).hexdigest()
        self.assertEqual(item.canonical_digest(), legacy_digest)

        repo = self.repository()
        original, _ = repo.accept(item)
        repo.connection.execute(
            "UPDATE jobs SET request_digest=?, submission_json=NULL WHERE job_id=?",
            (legacy_digest, original["job_id"]),
        )
        replayed, replay = repo.accept(submission("legacy-digest"))
        self.assertTrue(replay)
        self.assertEqual(replayed["job_id"], original["job_id"])

    def test_unset_materialization_source_preserves_v5_request_digest_and_replay(self):
        item = submission("v5-materialization-replay")
        legacy_payload = item.as_dict()
        for field in (
                "sync_relationship_id", "sync_generation_id", "source_access",
                "parallel_safe", "materialization_source_root"):
            legacy_payload.pop(field)
        legacy_json = json.dumps(
            legacy_payload, sort_keys=True, separators=(",", ":"),
        )
        legacy_digest = hashlib.sha256(legacy_json.encode()).hexdigest()
        self.assertEqual(item.canonical_digest(), legacy_digest)

        repo = self.repository()
        original, _ = repo.accept(item)
        repo.connection.execute(
            "UPDATE jobs SET request_digest=?, submission_json=NULL WHERE job_id=?",
            (legacy_digest, original["job_id"]),
        )
        replayed, replay = repo.accept(submission("v5-materialization-replay"))
        self.assertTrue(replay)
        self.assertEqual(replayed["job_id"], original["job_id"])

    def test_submission_snapshot_rejects_unbounded_compatibility_detail(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        item = JobSubmission(
            kind="ci", project_root="/tmp/project", project_identity="project-1",
            target_kind="local", workspace_label="ci", argv=("echo", "x"),
            deadline_seconds=60, source=SourceIdentity("source"),
            compatibility_differences=({"id": "act.demo", "detail": "x" * 2_049},),
        )
        with self.assertRaisesRegex(ValueError, "snapshot limit"):
            repo.accept(item)
        self.assertEqual(repo.list(), [])

    def test_version_two_registry_migrates_additively_and_legacy_rows_remain_readable(self):
        repo = self.repository()
        row, _ = repo.accept(submission())
        repo.close()
        self.repositories.remove(repo)
        with sqlite3.connect(self.path) as connection:
            columns = {item[1] for item in connection.execute("PRAGMA table_info(jobs)")}
            if "submission_json" in columns:
                connection.execute("ALTER TABLE jobs DROP COLUMN submission_json")
            connection.execute("UPDATE schema_meta SET value='2' WHERE key='schema_version'")
        reopened = self.repository()
        self.assertEqual(reopened.schema_version(), 7)
        self.assertIsNone(reopened.submission_snapshot(row["job_id"]))
        self.assertEqual(reopened.get(row["job_id"])["lifecycle"], "accepted")

    def test_request_id_conflict_fails_atomically(self):
        from sandbox.jobs.registry import RequestIdConflict
        from sandbox.jobs.models import JobSubmission, SourceIdentity

        repo = self.repository()
        repo.accept(submission())
        changed = JobSubmission(
            kind="test", project_root="/tmp/project", project_identity="project-1",
            target_kind="local", workspace_label="default", argv=("python", "-c", "pass"),
            deadline_seconds=60, request_id="request-1", source=SourceIdentity("sha256:source"),
        )
        with self.assertRaises(RequestIdConflict):
            repo.accept(changed)
        self.assertEqual(len(repo.list(limit=10)), 1)

    def test_concurrent_same_request_creates_one_job(self):
        job_ids = []
        errors = []

        def worker():
            try:
                row, _ = self.repository().accept(submission())
                job_ids.append(row["job_id"])
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(set(job_ids)), 1)

    def test_transitions_process_heartbeat_events_and_indexes_round_trip(self):
        repo = self.repository()
        row, _ = repo.accept(submission())
        job_id = row["job_id"]
        repo.transition(job_id, "queued")
        repo.transition(job_id, "running")
        repo.put_process_identity(job_id, host_boot_id="boot", supervisor_pid=10,
                                  supervisor_start_identity="100", supervisor_nonce_hash="hash",
                                  child_cgroup_path="/sandbox/job-fixture")
        repo.put_heartbeat(job_id, supervisor_at="2026-07-18T00:00:00Z",
                           health_evidence={"reason": "alive"})
        repo.append_event(job_id, "progress", {"current": 1})
        repo.upsert_output_stream(job_id, "stdout", bytes_stored=4, events_stored=1,
                                  next_sequence=1)
        repo.upsert_metrics_index(job_id, samples=1)
        repo.add_artifact(job_id, artifact_id="a1", display_name="report.txt",
                          stored_relative_path="artifacts/a1/report.txt", size_bytes=4,
                          sha256="0" * 64)
        snapshot = repo.snapshot(job_id)
        self.assertEqual(snapshot["lifecycle"], "running")
        self.assertEqual(snapshot["process"]["supervisor_pid"], 10)
        self.assertEqual(snapshot["process"]["child_cgroup_path"],
                         "/sandbox/job-fixture")
        self.assertEqual(snapshot["heartbeat"]["health_evidence"]["reason"], "alive")
        self.assertEqual(snapshot["output"][0]["bytes_stored"], 4)
        self.assertEqual(snapshot["metrics"]["samples"], 1)
        self.assertEqual(snapshot["artifacts"][0]["artifact_id"], "a1")

    def test_compatibility_differences_are_durable_with_job_snapshot(self):
        repo = self.repository()
        row, _ = repo.accept(submission())
        repo.record_compatibility_differences(row["job_id"], [{
            "id": "act.safe-mode", "workflow": ".github/workflows/ci.yml",
            "location": "jobs.release.steps[0]", "severity": "accepted",
            "accepted": True, "detail": "publish step skipped", "catalog_version": "v1",
        }])
        snapshot = repo.snapshot(row["job_id"])
        self.assertEqual(snapshot["compatibility_differences"][0]["difference_id"], "act.safe-mode")
        self.assertEqual(snapshot["compatibility_differences"][0]["accepted"], 1)

    def test_list_retention_candidates_orders_oldest_first_and_breaks_ties_deterministically(self):
        repo = self.repository()
        sub1, _ = repo.accept(submission("sub-1"))
        sub2, _ = repo.accept(submission("sub-2"))
        sub3, _ = repo.accept(submission("sub-3"))
        sub4, _ = repo.accept(submission("sub-4"))
        sub_active, _ = repo.accept(submission("sub-active"))

        # Transition to running then succeeded
        for sub in (sub1, sub2, sub3, sub4):
            repo.transition(sub["job_id"], "running")
            repo.transition(sub["job_id"], "succeeded", exit_code=0)
        repo.transition(sub_active["job_id"], "running")

        # sub1 and sub2 have same finished_at (tie); sub3 is older; sub4 is already completed cleanup
        repo.connection.execute("UPDATE jobs SET finished_at='2026-10-01T10:00:00Z' WHERE job_id=?", (sub3["job_id"],))
        repo.connection.execute("UPDATE jobs SET finished_at='2026-10-02T10:00:00Z' WHERE job_id=?", (sub1["job_id"],))
        repo.connection.execute("UPDATE jobs SET finished_at='2026-10-02T10:00:00Z' WHERE job_id=?", (sub2["job_id"],))
        repo.connection.execute("UPDATE jobs SET finished_at='2026-09-01T10:00:00Z', cleanup_state='completed' WHERE job_id=?", (sub4["job_id"],))

        candidates = repo.list_retention_candidates(limit=10)
        candidate_ids = [c["job_id"] for c in candidates]
        # sub4 is completed -> excluded. sub_active is running -> excluded.
        # sub3 is oldest (10-01) -> 1st.
        # sub1 and sub2 tie on finished (10-02) -> sub1 accepted earlier than sub2 -> sub1 before sub2.
        self.assertEqual(candidate_ids, [sub3["job_id"], sub1["job_id"], sub2["job_id"]])

    def test_list_retention_candidates_cursor_pagination_and_validation(self):
        repo = self.repository()
        with self.assertRaisesRegex(ValueError, "retention candidate limit"):
            repo.list_retention_candidates(limit=0)
        with self.assertRaisesRegex(ValueError, "retention candidate limit"):
            repo.list_retention_candidates(limit=201)

        subs = []
        for i in range(5):
            sub, _ = repo.accept(submission(f"paged-{i}"))
            subs.append(sub)
            repo.transition(sub["job_id"], "running")
            repo.transition(sub["job_id"], "succeeded", exit_code=0)
            repo.connection.execute(
                "UPDATE jobs SET finished_at=? WHERE job_id=?",
                (f"2026-10-0{i+1}T00:00:00Z", sub["job_id"]),
            )

        page1 = repo.list_retention_candidates(limit=2)
        self.assertEqual(len(page1), 2)
        self.assertEqual(page1[0]["job_id"], subs[0]["job_id"])
        self.assertEqual(page1[1]["job_id"], subs[1]["job_id"])

        page2 = repo.list_retention_candidates(limit=2, cursor_job_id=page1[-1]["job_id"])
        self.assertEqual(len(page2), 2)
        self.assertEqual(page2[0]["job_id"], subs[2]["job_id"])
        self.assertEqual(page2[1]["job_id"], subs[3]["job_id"])

        with self.assertRaisesRegex(ValueError, "cursor is stale"):
            repo.list_retention_candidates(limit=2, cursor_job_id="f" * 32)

    def test_list_retention_candidates_includes_unindexed_retained_non_ci_terminal_output(self):
        """Unindexed retained terminal non-CI jobs remain reachable candidates for reclamation."""
        repo = self.repository()
        # Old terminal non-CI job in cleanup_state='retained' without stream/artifact/metric index rows
        old_unindexed, _ = repo.accept(submission("old-unindexed"))
        repo.transition(old_unindexed["job_id"], "running")
        repo.transition(old_unindexed["job_id"], "succeeded", exit_code=0)
        repo.connection.execute(
            "UPDATE jobs SET finished_at='2026-09-01T10:00:00Z', cleanup_state='retained' WHERE job_id=?",
            (old_unindexed["job_id"],),
        )

        # Recent terminal non-CI job
        recent_unindexed, _ = repo.accept(submission("recent-unindexed"))
        repo.transition(recent_unindexed["job_id"], "running")
        repo.transition(recent_unindexed["job_id"], "succeeded", exit_code=0)
        repo.connection.execute(
            "UPDATE jobs SET finished_at='2026-11-01T10:00:00Z', cleanup_state='retained' WHERE job_id=?",
            (recent_unindexed["job_id"],),
        )

        # Active running job - must never be a candidate
        active_job, _ = repo.accept(submission("active-running"))
        repo.transition(active_job["job_id"], "running")

        # Completed non-CI job - excluded
        completed_job, _ = repo.accept(submission("completed-job"))
        repo.transition(completed_job["job_id"], "running")
        repo.transition(completed_job["job_id"], "succeeded", exit_code=0)
        repo.connection.execute(
            "UPDATE jobs SET finished_at='2026-08-01T10:00:00Z', cleanup_state='completed' WHERE job_id=?",
            (completed_job["job_id"],),
        )

        candidates = repo.list_retention_candidates(limit=10)
        cand_ids = [c["job_id"] for c in candidates]
        self.assertIn(old_unindexed["job_id"], cand_ids)
        self.assertIn(recent_unindexed["job_id"], cand_ids)
        self.assertNotIn(active_job["job_id"], cand_ids)
        self.assertNotIn(completed_job["job_id"], cand_ids)


if __name__ == "__main__":
    unittest.main()
