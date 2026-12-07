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

    def test_wal_commit_during_base_copy_is_included_without_owner_writes(self):
        # A large base used to keep the WAL frozen for its entire copy and
        # comparison, rejecting an ordinary append before WAL bytes were read.
        self.repository.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.repository.connection.execute(
            "UPDATE jobs SET output_completeness='complete' WHERE job_id=?", (self.job_id,))
        real_read = _trace_snapshot._read
        base_inode = self.path.stat().st_ino
        for reader in (self.trace, lambda: read_delivery_job_evidence(self.path, self.job_id)):
            self.repository.connection.execute(
                "UPDATE jobs SET lifecycle='running',exit_code=NULL,finished_at=NULL WHERE job_id=?",
                (self.job_id,))
            after_commit = []

            def read(descriptor, length, budget, *, offset=0):
                data = real_read(descriptor, length, budget, offset=offset)
                if os.fstat(descriptor).st_ino == base_inode and not after_commit:
                    self.repository.transition(self.job_id, 'succeeded', exit_code=0)
                    after_commit.append(self.fingerprints())
                return data

            real_connect = sqlite3.connect
            with patch.object(_trace_snapshot, '_read', side_effect=read):
                with patch.object(sqlite3, 'connect', wraps=real_connect) as connect:
                    result = reader()
            self.assert_known(result, 'succeeded')
            self.assertEqual(len(after_commit), 1)
            self.assertEqual(self.fingerprints(), after_commit[0])
            self.assertEqual([call.args[0] for call in connect.call_args_list], [':memory:'])

    def test_checkpoint_during_base_copy_still_fails_closed(self):
        real_read = _trace_snapshot._read
        base_inode = self.path.stat().st_ino
        for index, reader in enumerate((self.trace, lambda: read_delivery_job_evidence(self.path, self.job_id))):
            self.repository.connection.execute(
                "UPDATE jobs SET output_completeness=? WHERE job_id=?",
                ('partial' if index == 0 else 'complete', self.job_id))
            after_checkpoint = []

            def read(descriptor, length, budget, *, offset=0):
                data = real_read(descriptor, length, budget, offset=offset)
                if os.fstat(descriptor).st_ino == base_inode and not after_checkpoint:
                    self.repository.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    after_checkpoint.append(self.fingerprints())
                return data

            with patch.object(_trace_snapshot, '_read', side_effect=read):
                result = reader()
            self.assertEqual((result['state'], result['reason']),
                             ('partial', 'job_evidence_unavailable'))
            self.assertIsNone(result['job'])
            self.assertEqual(len(after_checkpoint), 1)
            self.assertEqual(self.fingerprints(), after_checkpoint[0])

    def test_checkpoint_after_base_read_with_coarse_timestamps_never_serves_stale_rows(self):
        # The base header is read before the WAL is sampled. A checkpoint in
        # between moves the committed row into the base and empties the WAL,
        # and with coarse timestamps the base identity cannot show it. Pages
        # are read only after the head is sampled, so the reader must see the
        # checkpointed row, never the stale pre-transition one.
        owner = self.repository.connection
        owner.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.repository.transition(self.job_id, 'succeeded', exit_code=0)
        real_read = _trace_snapshot._read
        real_identity = _trace_snapshot._identity
        base_inode = self.path.stat().st_ino
        checkpointed = []

        def read(descriptor, length, budget, *, offset=0):
            data = real_read(descriptor, length, budget, offset=offset)
            if not checkpointed and os.fstat(descriptor).st_ino == base_inode:
                checkpointed.append(owner.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
            return data

        with patch.object(_trace_snapshot, '_identity', side_effect=lambda st: real_identity(st)[:-2]), \
             patch.object(_trace_snapshot, '_read', side_effect=read):
            result = read_delivery_job_evidence(self.path, self.job_id)
        self.assertEqual(len(checkpointed), 1)
        self.assertEqual(checkpointed[0][0], 0)
        self.assertEqual(self.path.with_name(self.path.name + '-wal').stat().st_size, 0)
        self.assert_known(result, 'succeeded')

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


    def short_preads(self, *, interrupt=False):
        real = os.pread
        calls = []

        def pread(descriptor, length, offset):
            calls.append(length)
            if interrupt and len(calls) % 5 == 1:
                raise InterruptedError()
            return real(descriptor, min(length, 7), offset)

        return patch.object(os, 'pread', side_effect=pread), calls

    def test_short_and_interrupted_preads_still_serve_wal_and_base_rows(self):
        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                if checkpoint:
                    self.repository.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                    self.assertEqual(Path(str(self.path) + '-wal').stat().st_size, 0)
                before = self.fingerprints()
                patcher, calls = self.short_preads(interrupt=True)
                with patcher:
                    trace, legacy = self.readers()
                self.assert_known(trace)
                self.assert_known(legacy)
                self.assertTrue(any(length > 7 for length in calls))
                self.assertEqual(self.fingerprints(), before)

    def test_end_of_file_during_a_read_is_unavailable(self):
        with patch.object(os, 'pread', return_value=b''):
            with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
                _trace_snapshot._read(0, 16, _trace_snapshot.SnapshotBudget())

    def test_base_header_change_after_a_wal_page_one_read_is_refused(self):
        # Page 1 comes from the WAL here, so only the post-read check sees the base header.
        real = _trace_snapshot._read
        reads = []

        def read(descriptor, length, budget, *, offset=0):
            data = real(descriptor, length, budget, offset=offset)
            if length == 100 and offset == 0 and data[:16] == b'SQLite format 3\x00':
                reads.append(1)
                if len(reads) == 2:
                    data[60] ^= 1
            return data

        with patch.object(_trace_snapshot, '_read', side_effect=read):
            with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
                with _trace_snapshot._owner_pages(self.path, _trace_snapshot.SnapshotBudget()) as pages:
                    self.assertIn(1, pages.frames)
        self.assertEqual(len(reads), 2)


class _FakePages:
    def __init__(self, page_size=512, reserved=0):
        self.page_size = page_size
        self.usable = page_size - reserved
        self.store = {}
        self.visits = []

    def page(self, number):
        self.visits.append(number)
        if number not in self.store:
            raise _trace_snapshot.SnapshotUnavailable()
        return memoryview(self.store[number])

    def overflow(self, number, following, fill=b'o'):
        page = bytearray(fill * self.page_size)
        page[:4] = following.to_bytes(4, 'big')
        self.store[number] = bytes(page)


class BTreeBoundsTests(unittest.TestCase):
    # usable 512 gives a table-leaf local size of 39 bytes and 508 per overflow page.
    def leaf_cell(self, first_overflow):
        return b'l' * 39 + first_overflow.to_bytes(4, 'big')

    def test_valid_overflow_chain_is_read(self):
        pages = _FakePages()
        pages.overflow(2, 3)
        pages.overflow(3, 0)
        payload = _trace_snapshot._payload(pages, self.leaf_cell(2), 0, 39 + 2 * 508, False)
        self.assertEqual(len(payload), 39 + 2 * 508)
        self.assertEqual(pages.visits, [2, 3])

    def test_self_referencing_overflow_page_is_refused(self):
        pages = _FakePages()
        pages.overflow(2, 2)
        with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
            _trace_snapshot._payload(pages, self.leaf_cell(2), 0, 39 + 3 * 508, False)
        self.assertEqual(pages.visits, [2])

    def test_two_page_overflow_cycle_is_refused(self):
        pages = _FakePages()
        pages.overflow(2, 3)
        pages.overflow(3, 2)
        with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
            _trace_snapshot._payload(pages, self.leaf_cell(2), 0, 39 + 3 * 508, False)
        self.assertEqual(pages.visits, [2, 3])

    def test_cycle_that_fills_the_payload_is_refused_by_the_last_pointer(self):
        pages = _FakePages()
        pages.overflow(2, 3)
        pages.overflow(3, 2)
        with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
            _trace_snapshot._payload(pages, self.leaf_cell(2), 0, 39 + 2 * 508, False)

    def interior(self, pages, kind, cell):
        page = bytearray(pages.page_size)
        page[0] = kind
        page[3:5] = (1).to_bytes(2, 'big')
        page[8:12] = (9).to_bytes(4, 'big')
        page[12:14] = cell.to_bytes(2, 'big')
        pages.store[2] = bytes(page)

    def test_interior_cell_without_room_for_a_child_pointer_is_refused(self):
        for kind in (2, 5):
            for reserved in (0, 16):
                pages = _FakePages(reserved=reserved)
                with self.subTest(kind=kind, reserved=reserved):
                    self.interior(pages, kind, pages.usable - 4)
                    _trace_snapshot._node(pages, 2)
                    for cell in (pages.usable - 3, pages.usable - 1):
                        self.interior(pages, kind, cell)
                        with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
                            _trace_snapshot._node(pages, 2)

    def test_leaf_cell_near_the_end_is_still_accepted(self):
        pages = _FakePages()
        page = bytearray(pages.page_size)
        page[0] = 13
        page[3:5] = (1).to_bytes(2, 'big')
        page[8:10] = (pages.usable - 1).to_bytes(2, 'big')
        pages.store[2] = bytes(page)
        self.assertEqual(_trace_snapshot._node(pages, 2)[2], [pages.usable - 1])

    def test_interior_separator_never_reads_the_reserved_page_tail(self):
        # The child pointer ends exactly at the usable boundary, so the rowid
        # varint after it would start in the reserved bytes. Those bytes say
        # rowid 5, which would route a lookup for rowid 1 to the leaf below.
        pages = _FakePages(reserved=16)
        page = bytearray(pages.page_size)
        page[0] = 5
        page[3:5] = (1).to_bytes(2, 'big')
        page[8:12] = (9).to_bytes(4, 'big')
        cell = pages.usable - 4
        page[12:14] = cell.to_bytes(2, 'big')
        page[cell:cell + 4] = (3).to_bytes(4, 'big')
        page[pages.usable:] = b'\x05' * 16
        pages.store[2] = bytes(page)
        leaf = bytearray(pages.page_size)
        leaf[0] = 13
        leaf[3:5] = (1).to_bytes(2, 'big')
        leaf[8:10] = (100).to_bytes(2, 'big')
        leaf[100:105] = b'\x03\x01\x02\x01\x07'
        pages.store[3] = bytes(leaf)
        self.assertEqual(_trace_snapshot._table_find(pages, 3, 1), [7])
        with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
            _trace_snapshot._table_find(pages, 2, 1)
        index = bytearray(page)
        index[0] = 2
        pages.store[2] = bytes(index)
        with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
            _trace_snapshot._index_find(pages, 2, 1)
        self.assertEqual(len(_trace_snapshot._node(pages, 2)[0]), pages.usable)

    def test_record_value_past_the_payload_is_refused_before_decoding(self):
        for kind, body in ((4, b'\x01\x02'), (6, b'\x00' * 7), (13 + 2 * 4, b'abc'),
                           (12 + 2 * 3, b'\xff')):
            header = bytes([2, kind])
            with self.subTest(kind=kind):
                with self.assertRaises(_trace_snapshot.SnapshotUnavailable):
                    _trace_snapshot._record(header + body)
        self.assertEqual(_trace_snapshot._record(bytes([2, 4]) + b'\x00\x00\x01\x00'), [256])


class RegistryWalDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'jobs.sqlite3'

    def test_missing_files_report_zero_without_creating_them(self):
        result = _trace_snapshot.registry_wal_diagnostics(self.path)
        self.assertEqual(result, {'db_bytes': 0, 'wal_bytes': 0,
                                  'wal_limit_bytes': _trace_snapshot.WAL_BYTES,
                                  'wal_ratio': 0.0, 'wal_warning': False})
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_sizes_and_warning_threshold(self):
        wal = Path(str(self.path) + '-wal')
        self.path.write_bytes(b'd' * 4096)
        with patch.object(_trace_snapshot, 'WAL_BYTES', 1000):
            for size, warning in ((0, False), (749, False), (750, True), (1200, True)):
                with self.subTest(size=size):
                    wal.write_bytes(b'w' * size)
                    before = (self.path.read_bytes(), wal.read_bytes())
                    result = _trace_snapshot.registry_wal_diagnostics(self.path)
                    self.assertEqual(result['db_bytes'], 4096)
                    self.assertEqual(result['wal_bytes'], size)
                    self.assertEqual(result['wal_limit_bytes'], 1000)
                    self.assertEqual(result['wal_ratio'], round(size / 1000, 4))
                    self.assertIs(result['wal_warning'], warning)
                    self.assertEqual((self.path.read_bytes(), wal.read_bytes()), before)

    def test_the_real_cap_is_256_mib(self):
        result = _trace_snapshot.registry_wal_diagnostics(self.path)
        self.assertEqual(result['wal_limit_bytes'], 256 * 1024 * 1024)

    def test_unreadable_files_report_unknown_sizes_instead_of_raising(self):
        self.path.write_bytes(b'd' * 4096)
        real_stat = os.stat

        def denied(path, *args, **kwargs):
            if str(path).endswith('-wal'):
                raise PermissionError(13, 'denied')
            return real_stat(path, *args, **kwargs)

        with patch.object(_trace_snapshot.os, 'stat', side_effect=denied):
            result = _trace_snapshot.registry_wal_diagnostics(self.path)
        self.assertEqual(result, {'db_bytes': 4096, 'wal_bytes': None,
                                  'wal_limit_bytes': _trace_snapshot.WAL_BYTES,
                                  'wal_ratio': None, 'wal_warning': None})
        with patch.object(_trace_snapshot.os, 'stat', side_effect=PermissionError(13, 'denied')):
            result = _trace_snapshot.registry_wal_diagnostics(self.path)
        self.assertIsNone(result['db_bytes'])
        self.assertIsNone(result['wal_bytes'])

    def test_a_non_regular_wal_counts_as_zero(self):
        Path(str(self.path) + '-wal').mkdir()
        self.assertEqual(_trace_snapshot.registry_wal_diagnostics(self.path)['wal_bytes'], 0)


if __name__ == '__main__':
    unittest.main()
