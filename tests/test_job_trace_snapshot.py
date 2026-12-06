"""Regressions from the local WAL job-evidence acceptance observations."""

import hashlib
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.delivery.trace_models import TraceContractError, TraceQueryBudget
from sandbox.jobs import _trace_snapshot
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.registry import (
    JobRepository, read_delivery_job_evidence, read_trace_job_evidence,
)


@unittest.skipUnless(hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'pread') and
                     hasattr(sqlite3.Connection, 'deserialize'),
                     'Owner snapshot format requires POSIX reads and SQLite deserialize')
class JobTraceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'registry.sqlite3'
        self.control = self.root / 'control'
        self.control.mkdir()
        self.repository = JobRepository(self.path)
        self.addCleanup(self.repository.close)
        self.repository.connection.execute('PRAGMA wal_autocheckpoint=0')
        item = JobSubmission(
            kind='exec', project_root=str(self.control), project_identity='project-fixture',
            target_kind='local', workspace_label='default', deadline_seconds=60,
            request_id='snapshot-owner-prepare',
            argv=('/usr/bin/node', str(self.control / 'node_modules/tsx/dist/cli.mjs'),
                  str(self.control / 'scripts/hosted-deployment/worker.ts'),
                  'prepare', str(self.root / 'private-run')),
            source=SourceIdentity('sha256:' + 'a' * 64, 'b' * 40),
        )
        row, _ = self.repository.accept(item)
        self.job_id = row['job_id']
        self.repository.transition(self.job_id, 'running')
        self.repository.put_process_identity(
            self.job_id, host_boot_id='fixture-boot', supervisor_pid=100,
            supervisor_start_identity='fixture-supervisor', supervisor_nonce_hash='c' * 64,
            child_pid=101, child_pgid=101, child_start_identity='fixture-child',
        )
        self.binding = {
            'role': 'prepare_job', 'request_id': item.request_id,
            'control_root_digest': 'sha256:' + hashlib.sha256(str(self.control).encode()).hexdigest(),
            'control_source_commit': 'b' * 40,
        }

    def trace(self, path=None, budget=None):
        return read_trace_job_evidence(
            path or self.path, self.job_id, **self.binding,
            budget=budget or TraceQueryBudget(time.monotonic() + 5),
        )

    def readers(self, path=None):
        return self.trace(path), read_delivery_job_evidence(path or self.path, self.job_id)

    def fingerprints(self, directory=None):
        directory = directory or self.root
        return {path.name: (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
                for path in directory.iterdir() if path.is_file()}

    def assert_known(self, result, lifecycle='running'):
        self.assertEqual(result['state'], 'known', result)
        self.assertEqual(result['job']['job_id'], self.job_id)
        self.assertEqual(result['job']['lifecycle'], lifecycle)

    def assert_partial(self, path):
        before = self.fingerprints(path.parent)
        for result in self.readers(path):
            self.assertEqual(result['state'], 'partial', result)
            self.assertIsNone(result['job'])
            self.assertEqual(result['reason'], 'job_evidence_unavailable')
        self.assertEqual(self.fingerprints(path.parent), before)

    def copied_owner(self, label):
        directory = self.root / label
        directory.mkdir()
        for suffix in ('', '-wal', '-shm'):
            (directory / ('registry.sqlite3' + suffix)).write_bytes(
                Path(str(self.path) + suffix).read_bytes())
        return directory / 'registry.sqlite3'

    def test_both_readers_serve_wal_only_rows_without_source_connections_or_writes(self):
        self.assertEqual(self.path.stat().st_size, 4096)
        self.assertGreater(Path(str(self.path) + '-wal').stat().st_size, 4096)
        before = self.fingerprints()
        real_connect = sqlite3.connect
        destinations = []

        def connect(database, *args, **kwargs):
            destinations.append(database)
            return real_connect(database, *args, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=connect):
            trace, legacy = self.readers()
        self.assert_known(trace)
        self.assert_known(legacy)
        self.assertEqual(destinations, [':memory:', ':memory:'])
        self.assertEqual(self.fingerprints(), before)
        self.assertEqual(trace['submission']['control_source_commit'], 'b' * 40)
        self.assertNotIn('argv', trace['submission'])
        self.assertNotIn('project_root', trace['job'])

    def test_uncommitted_change_is_invisible_then_committed_change_is_visible(self):
        owner = self.repository.connection
        owner.execute('BEGIN IMMEDIATE')
        owner.execute("UPDATE jobs SET lifecycle='succeeded',exit_code=0 WHERE job_id=?", (self.job_id,))
        before = self.fingerprints()
        for result in self.readers():
            self.assert_known(result)
        self.assertEqual(self.fingerprints(), before)
        owner.commit()
        before = self.fingerprints()
        for result in self.readers():
            self.assert_known(result, 'succeeded')
        self.assertEqual(self.fingerprints(), before)

    def test_reused_wal_suffix_does_not_replace_the_published_head(self):
        owner = self.repository.connection
        owner.execute('CREATE TABLE fixture_padding(value BLOB)')
        owner.execute('BEGIN IMMEDIATE')
        owner.executemany('INSERT INTO fixture_padding VALUES (?)', [(b'x' * 2048,) for _ in range(20)])
        owner.commit()
        owner.execute('PRAGMA wal_checkpoint(RESTART)').fetchone()
        owner.execute("UPDATE jobs SET output_completeness='complete' WHERE job_id=?", (self.job_id,))
        head = Path(str(self.path) + '-shm').read_bytes()[:48]
        page_size = struct.unpack('=H', head[14:16])[0]
        frame_count = struct.unpack('=I', head[16:20])[0]
        prefix = 32 + frame_count * (24 + page_size)
        self.assertGreater(Path(str(self.path) + '-wal').stat().st_size, prefix)
        before = self.fingerprints()
        trace, legacy = self.readers()
        self.assert_known(trace)
        self.assert_known(legacy)
        self.assertEqual(trace['job']['output_completeness'], 'complete')
        self.assertEqual(self.fingerprints(), before)

    def test_zero_wal_and_closed_base_do_not_create_or_modify_sidecars(self):
        self.repository.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        self.assertEqual(Path(str(self.path) + '-wal').stat().st_size, 0)
        before = self.fingerprints()
        for result in self.readers():
            self.assert_known(result)
        self.assertEqual(self.fingerprints(), before)
        self.repository.close()
        before = self.fingerprints()
        for result in self.readers():
            self.assert_known(result)
        self.assertEqual(self.fingerprints(), before)
        # SQLite may retain empty sidecars on close. A copied checkpointed
        # base independently exercises the genuinely absent-sidecar branch.
        directory = self.root / 'checkpointed-copy'
        directory.mkdir()
        path = directory / 'registry.sqlite3'
        path.write_bytes(self.path.read_bytes())
        before = self.fingerprints(directory)
        for result in self.readers(path):
            self.assert_known(result)
        self.assertEqual(self.fingerprints(directory), before)
        self.assertFalse(Path(str(path) + '-wal').exists())
        self.assertFalse(Path(str(path) + '-shm').exists())

    def test_selected_frame_corruption_and_short_prefix_fail_closed(self):
        for label in ('checksum', 'short-prefix'):
            with self.subTest(label=label):
                path = self.copied_owner(label)
                wal_path = Path(str(path) + '-wal')
                wal = bytearray(wal_path.read_bytes())
                if label == 'checksum':
                    wal[32 + 24] ^= 1
                else:
                    del wal[-7:]
                wal_path.write_bytes(wal)
                self.assert_partial(path)

    def test_bad_header_or_index_and_missing_shm_fail_closed(self):
        for label in ('header-checksum', 'index-copy', 'missing-shm'):
            with self.subTest(label=label):
                path = self.copied_owner(label)
                if label == 'missing-shm':
                    Path(str(path) + '-shm').unlink()
                else:
                    source = Path(str(path) + ('-wal' if label == 'header-checksum' else '-shm'))
                    data = bytearray(source.read_bytes())
                    data[24 if label == 'header-checksum' else 0] ^= 1
                    source.write_bytes(data)
                self.assert_partial(path)

    def test_final_symlink_and_nonregular_source_are_not_followed(self):
        directory = self.root / 'unsafe'
        directory.mkdir()
        path = directory / 'registry.sqlite3'
        path.symlink_to(self.path)
        self.assert_partial(path)
        path.unlink()
        if hasattr(os, 'mkfifo'):
            os.mkfifo(path)
            for result in self.readers(path):
                self.assertEqual(result['state'], 'partial')
                self.assertIsNone(result['job'])

    def test_a_registry_past_the_old_32_mib_cap_still_serves_delivery_evidence(self):
        # xspeed-dev 2026-11-16: 29.9 MB database + 4.2 MB WAL refused every
        # nested apply's admission as recovery_context_invalid.
        payload = '{"chunk":"' + 'x' * 4000 + '"}'
        with self.repository.transaction(immediate=True) as connection:
            connection.executemany(
                "INSERT INTO job_events(job_id, sequence, kind, occurred_at, payload_json) VALUES(?,?,?,?,?)",
                ((self.job_id, 1000 + index, 'output', '2026-11-16T00:00:00Z', payload)
                 for index in range(9000)))
        # Like the server: the bulk sits in the database file and the WAL
        # holds only recent writes (one transaction this size would put all of
        # it in the WAL, which auto-checkpointing never lets a live one reach).
        self.repository.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        with self.repository.transaction(immediate=True) as connection:
            connection.execute(
                "INSERT INTO job_events(job_id, sequence, kind, occurred_at, payload_json) VALUES(?,?,?,?,?)",
                (self.job_id, 99999, 'output', '2026-11-16T00:00:00Z', payload))
        self.assertGreater(Path(str(self.path) + '-wal').stat().st_size, 0)
        size = sum(path.stat().st_size for path in self.root.glob('registry.sqlite3*'))
        self.assertGreater(size, 34 * 1000 * 1000)
        result = read_delivery_job_evidence(self.path, self.job_id)
        self.assertEqual((result['state'], result['reason']), ('known', None))
        self.assertEqual(result['job']['lifecycle'], 'running')

    def test_oversized_wal_is_partial_without_reading_its_body(self):
        path = self.copied_owner('oversized')
        wal = Path(str(path) + '-wal')
        with wal.open('r+b') as handle:
            handle.truncate(_trace_snapshot.WAL_BYTES + 1)
        before = {item.name: (item.stat().st_size, item.stat().st_mtime_ns)
                  for item in path.parent.iterdir()}
        with patch.object(_trace_snapshot.os, 'pread', side_effect=AssertionError('oversized body read')):
            for result in self.readers(path):
                self.assertEqual(result['state'], 'partial')
                self.assertIsNone(result['job'])
        self.assertEqual({item.name: (item.stat().st_size, item.stat().st_mtime_ns)
                          for item in path.parent.iterdir()}, before)

    def test_a_registry_past_the_old_256_mib_cap_admits_a_new_job_and_serves_an_old_one(self):
        # xspeed-dev 2026-12-06: 273.6 MB database + 3.7 MB WAL of job history
        # refused every nested apply's admission as recovery_context_invalid.
        from sandbox.delivery import admission
        directory = self.root / 'history'
        directory.mkdir()
        path = directory / 'registry.sqlite3'
        with sqlite3.connect(path) as padding:
            padding.execute('CREATE TABLE fixture_padding(value BLOB)')
            padding.executemany('INSERT INTO fixture_padding VALUES (zeroblob(?))',
                                ((1024 * 1024,) for _ in range(270)))
        padding.close()
        owner = JobRepository(path)
        self.addCleanup(owner.close)
        owner.connection.execute('PRAGMA wal_autocheckpoint=0')
        root = self.control.resolve()
        digest = 'sha256:' + hashlib.sha256(str(root).encode()).hexdigest()

        def submit(request_id):
            row, _ = owner.accept(JobSubmission(
                kind='exec', project_root=str(root), project_identity='project-fixture',
                target_kind='local', workspace_label='default', deadline_seconds=60,
                request_id=request_id, argv=('/usr/bin/true',),
                source=SourceIdentity(digest, 'b' * 40)))
            owner.transition(row['job_id'], 'running')
            return row['job_id']

        old = submit('history-old')
        owner.transition(old, 'succeeded', exit_code=0)
        owner.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        new = submit('history-nested-apply')
        owner.put_process_identity(
            new, host_boot_id='11111111-2222-3333-4444-555555555555', supervisor_pid=100,
            supervisor_start_identity='fixture-supervisor', supervisor_nonce_hash='c' * 64,
            child_pid=101, child_pgid=101, child_start_identity='fixture-child')
        self.assertGreater(path.stat().st_size, 256 * 1024 * 1024)
        self.assertGreater(Path(str(path) + '-wal').stat().st_size, 0)
        before = {item.name: (item.stat().st_size, item.stat().st_mtime_ns)
                  for item in directory.iterdir()}
        real_page = _trace_snapshot._Pages.page
        visited = []

        def page(pages, number):
            visited.append(number)
            return real_page(pages, number)

        environment = {'SANDBOX_DURABLE_JOB_ID': new, 'SANDBOX_DURABLE_REQUEST_ID': 'history-nested-apply',
                       'SANDBOX_DURABLE_PROJECT_IDENTITY': 'project-fixture',
                       'SANDBOX_DURABLE_PROJECT_ROOT_DIGEST': digest,
                       'SANDBOX_DURABLE_SOURCE_IDENTITY': digest, 'SANDBOX_DURABLE_SOURCE_COMMIT': 'b' * 40}
        child = SimpleNamespace(host_boot_id='11111111-2222-3333-4444-555555555555',
                                start_identity='fixture-child')
        git = [SimpleNamespace(stdout='b' * 40 + '\n'), SimpleNamespace(stdout='')]
        with patch.object(_trace_snapshot._Pages, 'page', page), \
                patch.dict(os.environ, environment), \
                patch.object(admission, 'capture_process_identity', return_value=child), \
                patch.object(admission.os, 'getpgid', return_value=101), \
                patch.object(admission.os, 'getpgrp', return_value=101), \
                patch.object(admission.subprocess, 'run', side_effect=git):
            fields = admission.validate_durable_context(
                root, database_path=path, project_identity='project-fixture', wait_seconds=1)
            receipt = read_delivery_job_evidence(path, old)
        self.assertEqual(fields['job_id'], new)
        self.assertEqual(receipt['job']['job_id'], old)
        self.assertEqual(receipt['job']['request_id'], 'history-old')
        self.assertEqual((receipt['job']['lifecycle'], receipt['job']['finished_at'] is not None),
                         ('succeeded', True))
        # Each read follows its rows' B-tree paths, never the 270 MiB of history.
        self.assertLess(len(visited), 100)
        self.assertEqual({item.name: (item.stat().st_size, item.stat().st_mtime_ns)
                          for item in directory.iterdir()}, before)

    def test_rows_written_before_a_later_column_read_with_its_declared_default(self):
        path = self.root / 'altered.sqlite3'
        owner = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(owner.close)
        owner.execute('PRAGMA journal_mode=WAL')
        owner.execute('CREATE TABLE items(key TEXT PRIMARY KEY, value TEXT)')
        owner.execute("INSERT INTO items VALUES ('early', 'one')")
        owner.execute("ALTER TABLE items ADD COLUMN state TEXT NOT NULL DEFAULT 'kept'")
        owner.execute("INSERT INTO items VALUES ('late', 'two', 'changed')")
        before = self.fingerprints()
        for key, expected in (('early', ('one', 'kept')), ('late', ('two', 'changed'))):
            private = _trace_snapshot.read_connection(
                path, budget=TraceQueryBudget(time.monotonic() + 5), rows=(('items', 'key', key),))
            try:
                self.assertEqual(tuple(private.execute('SELECT value, state FROM items').fetchall()[0]),
                                 expected)
            finally:
                private.close()
        self.assertEqual(self.fingerprints(), before)

    def test_expired_shared_budget_stops_before_opening_owner_state(self):
        budget = TraceQueryBudget(time.monotonic() - 1)
        with patch.object(_trace_snapshot.os, 'open', side_effect=AssertionError('expired owner read')):
            with self.assertRaises(TraceContractError) as caught:
                self.trace(budget=budget)
        self.assertEqual(caught.exception.code, 'budget_exhausted')

    def test_missing_database_preserves_missing_result_without_creating_state(self):
        directory = self.root / 'missing'
        directory.mkdir()
        for result in self.readers(directory / 'registry.sqlite3'):
            self.assertEqual((result['state'], result['reason']), ('missing', 'job_missing'))
        self.assertEqual(list(directory.iterdir()), [])

    def test_integer_primary_key_is_restored_from_the_rowid(self):
        path = self.root / 'numbered.sqlite3'
        owner = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(owner.close)
        owner.execute('PRAGMA journal_mode=WAL')
        owner.execute('CREATE TABLE numbered(id INTEGER PRIMARY KEY, key TEXT UNIQUE, value TEXT)')
        owner.executemany('INSERT INTO numbered VALUES (?, ?, ?)',
                          [(index * 7, 'key-%d' % index, 'v%d' % index) for index in range(1, 300)])
        private = _trace_snapshot.read_connection(
            path, budget=TraceQueryBudget(time.monotonic() + 5), rows=(('numbered', 'key', 'key-123'),))
        try:
            self.assertEqual([tuple(row) for row in private.execute('SELECT id, key, value FROM numbered')],
                             [(861, 'key-123', 'v123')])
        finally:
            private.close()

    def autovacuum_owner(self, name):
        path = self.root / name
        owner = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(owner.close)
        owner.execute('PRAGMA page_size=512')
        owner.execute('PRAGMA auto_vacuum=FULL')
        owner.execute('VACUUM')
        owner.execute('PRAGMA journal_mode=WAL')
        owner.execute('PRAGMA wal_autocheckpoint=0')
        owner.execute('CREATE TABLE payloads(key TEXT PRIMARY KEY, value BLOB)')
        owner.execute('BEGIN IMMEDIATE')
        owner.executemany('INSERT INTO payloads VALUES (?, ?)',
                          [('key-%03d' % index, b'a' * 400) for index in range(64)])
        owner.commit()
        owner.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        return path, owner

    def assert_private_matches_owner(self, path, owner):
        # 400-byte values on 512-byte pages: every row spills to an overflow page.
        expected = dict(owner.execute('SELECT key, value FROM payloads').fetchall())
        before = self.fingerprints()
        for key in sorted(expected) + ['key-063', 'absent']:
            private = _trace_snapshot.read_connection(
                path, budget=TraceQueryBudget(time.monotonic() + 5), rows=(('payloads', 'key', key),))
            try:
                actual = private.execute('SELECT key, value FROM payloads').fetchall()
                self.assertEqual([tuple(row) for row in actual],
                                 [(key, expected[key])] if key in expected else [])
                self.assertEqual(private.execute('PRAGMA query_only').fetchone()[0], 1)
            finally:
                private.close()
        self.assertEqual(self.fingerprints(), before)

    def test_committed_truncation_then_extension_preserves_current_page_contents(self):
        path, owner = self.autovacuum_owner('truncate-extend.sqlite3')
        grown_pages = owner.execute('PRAGMA page_count').fetchone()[0]
        owner.execute('DELETE FROM payloads WHERE rowid>4')
        shrunk_pages = owner.execute('PRAGMA page_count').fetchone()[0]
        self.assertLess(shrunk_pages, grown_pages)
        owner.execute('BEGIN IMMEDIATE')
        owner.executemany('INSERT INTO payloads VALUES (?, ?)',
                          [('new-%02d' % index, b'z' * 400) for index in range(12)])
        owner.commit()
        self.assertGreater(owner.execute('PRAGMA page_count').fetchone()[0], shrunk_pages)
        self.assert_private_matches_owner(path, owner)

    def test_checkpointed_truncation_does_not_require_deleted_historical_base_pages(self):
        path, owner = self.autovacuum_owner('checkpointed-truncate.sqlite3')
        original_bytes = path.stat().st_size
        owner.execute("UPDATE payloads SET value=? WHERE key='key-000'", (b'b' * 400,))
        owner.execute('DELETE FROM payloads WHERE rowid>4')
        owner.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        self.assertLess(path.stat().st_size, original_bytes)
        self.assertGreater(Path(str(path) + '-wal').stat().st_size, 32)
        self.assert_private_matches_owner(path, owner)


if __name__ == '__main__':
    unittest.main()
