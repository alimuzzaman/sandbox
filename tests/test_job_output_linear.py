"""Durable job output costs work in proportion to its chunks, counted and never timed."""
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.jobs import output as output_module
from sandbox.jobs.models import JobSubmission, Lifecycle, OutputQuery, SourceIdentity
from sandbox.jobs.output import JobOutputStore, OutputError
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage


class JobOutputLinearTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repository = JobRepository(Path(temp.name) / "jobs.sqlite")
        self.addCleanup(self.repository.close)
        self.storage = JobStorage(temp.name, free_disk_reserve=0)
        self.parsed = 0
        parse = output_module._parse_event

        def counted(line):
            self.parsed += 1
            return parse(line)

        patcher = patch.object(output_module, "_parse_event", counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def store(self, name):
        job, _ = self.repository.accept(JobSubmission(
            "test", "/p", "p", "local", name, ("echo", "x"), 60, SourceIdentity("s")))
        self.storage.job_dir(job["job_id"], create=True)
        return JobOutputStore(self.storage, self.repository, job["job_id"])

    def filled(self, chunks):
        store = self.store(f"w{chunks}")
        for number in range(chunks):
            store.append("stdout", b"%07d\n" % number)
        return store

    def count(self, call):
        self.parsed = 0
        value = call()
        return value, self.parsed

    def rows(self, store):
        return {row["stream"]: row for row in self.repository.snapshot(store.job_id)["output"]}

    def test_appends_parse_no_retained_events_and_sealing_reads_the_files_once(self):
        for chunks in (32, 128, 512):
            with self.subTest(chunks=chunks):
                with patch.object(JobOutputStore, "_load_state", autospec=True,
                                  side_effect=JobOutputStore._load_state) as loads:
                    store, parsed = self.count(lambda: self.filled(chunks))
                    self.assertEqual((parsed, loads.call_count), (0, 1))
                    _, parsed = self.count(store.complete)
                    self.assertEqual((parsed, loads.call_count), (chunks, 2))
                row = self.rows(store)["stdout"]
                self.assertEqual((row["events_stored"], row["bytes_stored"]), (chunks, chunks * 8))

    def test_a_reopened_store_reads_the_retained_events_once(self):
        first = self.filled(64)
        second = JobOutputStore(self.storage, self.repository, first.job_id)
        _, parsed = self.count(lambda: [second.append("stderr", b"more\n") for _ in range(64)])
        self.assertEqual(parsed, 64)
        self.assertEqual(self.rows(second)["combined"]["events_stored"], 128)

    def test_a_tail_page_parses_the_same_few_events_for_any_log_size(self):
        counts = set()
        for chunks in (32, 512):
            store = self.filled(chunks)
            page, parsed = self.count(lambda: store.read(OutputQuery(tail_bytes=32)))
            self.assertEqual(page["events_read"], 4)
            counts.add(parsed)
        self.assertEqual(len(counts), 1)
        self.assertLess(counts.pop(), 10)

    def test_following_a_log_page_by_page_parses_each_event_a_bounded_number_of_times(self):
        for chunks in (64, 512):
            with self.subTest(chunks=chunks):
                store = self.filled(chunks)

                def follow():
                    cursor, data, pages = None, "", 0
                    while True:
                        page = store.read(OutputQuery(cursor=cursor, max_events=8))
                        cursor, data, pages = page["cursor"], data + page["data"], pages + 1
                        if not page["has_more"]:
                            return data, pages

                (data, pages), parsed = self.count(follow)
                self.assertEqual(data, "".join("%07d\n" % number for number in range(chunks)))
                # Per page: its events, the ends of the range and one bisection.
                size = store._events_path.stat().st_size
                self.assertLessEqual(parsed, chunks + pages * (8 + size.bit_length()))

    def test_an_idle_wait_does_not_parse_the_log_again(self):
        store = self.filled(256)
        cursor = store.read(OutputQuery(tail_bytes=8))["cursor"]
        page, parsed = self.count(lambda: store.read(OutputQuery(cursor=cursor, wait_seconds=1)))
        self.assertEqual((page["data"], page["cursor"], page["has_more"]), ("", cursor, False))
        self.assertLess(parsed, 10)

    def test_appends_follow_another_writer_and_a_failed_write(self):
        one = self.store("shared")
        two = JobOutputStore(self.storage, self.repository, one.job_id)
        one.append("stdout", b"a\n"); two.append("stdout", b"b\n"); one.append("stdout", b"c\n")
        with patch.object(output_module.os, "fsync", side_effect=OSError("full")):
            with self.assertRaises(OutputError):
                one.append("stdout", b"lost\n")
        # Bytes that reached the segment without an index entry stay counted, unreferenced.
        event = one.append("stdout", b"d\n")
        self.assertEqual((event.sequence, event.offset), (3, 11))
        page = one.read(OutputQuery())
        self.assertEqual(page["data"], "a\nb\nc\nd\n")
        self.assertEqual([item["sequence"] for item in page["events"]], [0, 1, 2, 3])
        retained = (one.directory / "stdout" / "00000000.bin").read_bytes()
        self.assertEqual(self.rows(one)["stdout"]["sha256"], hashlib.sha256(retained).hexdigest())

    def test_sealing_hashes_the_files_and_not_the_writer_memory(self):
        store = self.filled(2)
        path = store.directory / "stdout" / "00000000.bin"
        path.write_bytes(b"X" * path.stat().st_size)
        store.complete()
        self.assertEqual(self.rows(store)["stdout"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_an_old_single_file_job_directory_is_read_and_continued(self):
        store = self.store("old")
        (store.directory / "stdout.bin").write_bytes(b"one\ntwo\n")
        (store.directory / "stderr.bin").write_bytes(b"err\n")
        events = (("stdout", 0), ("stderr", 0), ("stdout", 4))
        store._events_path.write_text("".join(json.dumps(
            {"sequence": number, "stream": stream, "offset": offset, "size": 4, "timestamp": 1.0}) + "\n"
            for number, (stream, offset) in enumerate(events)))
        self.assertEqual(store.read(OutputQuery())["data"], "one\nerr\ntwo\n")
        self.assertEqual(store.append("stdout", b"three\n").as_dict()["offset"], 8)
        self.assertEqual((store.directory / "stdout.bin").read_bytes(), b"one\ntwo\nthree\n")
        self.assertFalse((store.directory / "stdout").exists())
        self.assertEqual(store.read(OutputQuery(stream="stdout", tail_bytes=6))["data"], "three\n")

    def reopened(self, store):
        other = JobOutputStore(self.storage, self.repository, store.job_id)
        other.segment_bytes = store.segment_bytes
        return other

    def one_event_pages(self, store):
        cursor, pages = None, []
        while True:
            page = store.read(OutputQuery(cursor=cursor, max_events=1))
            pages.append(page["data"])
            cursor = page["cursor"]
            if not page["has_more"]:
                return pages

    def assert_consistent(self, store):
        """Sequences are distinct, and rows and offsets match the files."""
        events = [json.loads(line) for line in store._events_path.read_bytes().splitlines()]
        self.assertEqual([event["sequence"] for event in events], list(range(len(events))))
        rows = self.rows(store)
        for stream in ("stdout", "stderr"):
            paths = store._segment_paths(stream)
            if paths:
                data = b"".join(path.read_bytes() for path in paths)
                self.assertEqual((rows[stream]["bytes_stored"], rows[stream]["sha256"]),
                                 (len(data), hashlib.sha256(data).hexdigest()))
                self.assertTrue(all(event["offset"] + event["size"] <= len(data)
                                    for event in events if event["stream"] == stream))
        self.assertEqual(rows["combined"]["sha256"],
                         hashlib.sha256(store._events_path.read_bytes()).hexdigest())

    def test_a_job_can_be_started_by_only_one_supervisor(self):
        store = self.store("fence")
        self.repository.transition(store.job_id, Lifecycle.RUNNING)
        with self.assertRaisesRegex(ValueError, "invalid job lifecycle transition"):
            self.repository.transition(store.job_id, Lifecycle.RUNNING)

    def test_interleaved_writers_and_rollover_failure_preserve_cursor_bytes(self):
        with self.subTest("a writer paused before its index entry"):
            first = self.store("paused")
            first.append("stdout", b"zero\n")
            self.reopened(first).append("stderr", b"one\n")
            stored, committed, failures = threading.Event(), threading.Event(), []

            def other_writer():
                try:
                    # Its own SQLite connection, as another process would have.
                    repository = JobRepository(self.repository.path)
                    try:
                        second = JobOutputStore(self.storage, repository, first.job_id)
                        self.assertTrue(stored.wait(10))
                        second.append("stderr", b"from B\n")
                        committed.set()
                    finally:
                        repository.close()
                except BaseException as exc:  # noqa: BLE001 - reported below
                    failures.append(exc)

            append_stream = first._append_stream

            def paused(*args):
                offset = append_stream(*args)
                stored.set()
                # The other writer has every chance to commit here, and must not.
                self.assertFalse(committed.wait(.5))
                return offset

            thread = threading.Thread(target=other_writer)
            thread.start()
            with patch.object(first, "_append_stream", paused):
                first.append("stdout", b"from A\n")
            thread.join(10)
            self.assertEqual((failures, committed.is_set()), ([], True))
            self.assertEqual(self.one_event_pages(first), ["zero\n", "one\n", "from A\n", "from B\n"])
            first.append("stdout", b"after\n")
            first.complete()
            self.assert_consistent(first)

        with self.subTest("a writer that died after starting the next segment"):
            first = self.store("rollover")
            first.segment_bytes = 4
            second = self.reopened(first)
            first.append("stdout", b"aaa\n")
            # It stored its bytes in a new segment and never reached the index.
            second._append_stream(second._writer_state("stdout"), "stdout", b"BBB\n")
            event = first.append("stdout", b"ccc\n")
            self.assertEqual((event.sequence, event.offset), (1, 8))
            self.assertEqual(self.one_event_pages(first), ["aaa\n", "ccc\n"])
            self.assert_consistent(first)

        with self.subTest("a last segment replaced at the same size"):
            store = self.store("replaced")
            store.append("stdout", b"old\n")
            path = store.directory / "stdout" / "00000000.bin"
            replacement = path.with_suffix(".new")
            replacement.write_bytes(b"new\n")
            replacement.replace(path)
            store.append("stdout", b"next\n")
            self.assertEqual(self.one_event_pages(store), ["new\n", "next\n"])
            self.assert_consistent(store)

        with self.subTest("an earlier segment truncated"):
            store = self.store("truncated")
            store.segment_bytes = 4
            for data in (b"aaa\n", b"bbb\n", b"ccc\n"):
                store.append("stdout", data)
            (store.directory / "stdout" / "00000000.bin").write_bytes(b"a")
            store.complete()
            self.assertEqual(self.rows(store)["stdout"]["bytes_stored"], 9)
            event = self.reopened(store).append("stdout", b"ddd\n")
            self.assertEqual((event.sequence, event.offset), (3, 9))
            self.assertEqual(store.read(OutputQuery(tail_bytes=4))["data"], "ddd\n")

    def test_segment_visits_scale_with_retained_output(self):
        visits = []
        real_stat, real_open, real_glob = Path.stat, Path.open, Path.glob

        def segment(path):
            return path.suffix == ".bin"

        def stat(path, **kwargs):
            visits.extend([path] * segment(path))
            return real_stat(path, **kwargs)

        def opened(path, *args, **kwargs):
            visits.extend([path] * segment(path))
            return real_open(path, *args, **kwargs)

        def glob(path, *args, **kwargs):
            found = list(real_glob(path, *args, **kwargs))
            visits.extend(found)
            return found

        writes, pages = {}, {}
        with patch.object(Path, "stat", stat), patch.object(Path, "open", opened), \
                patch.object(Path, "glob", glob):
            for chunks in (32, 128):
                store = self.store(f"segments{chunks}")
                store.segment_bytes = 8
                visits.clear()
                for number in range(chunks):
                    store.append("stdout", b"%07d\n" % number)
                writes[chunks] = len(visits)
                visits.clear()
                page = store.read(OutputQuery())
                pages[chunks] = len(visits)
                self.assertEqual(page["events_read"], chunks)
        # Per append: the last segment, the next one and the write.
        self.assertLessEqual(writes[32], 32 * 3)
        self.assertLessEqual(writes[128], 128 * 3)
        # Per page: list and measure each segment once, then open the one an event is in.
        self.assertLessEqual(pages[32], 32 * 3)
        self.assertLessEqual(pages[128], 128 * 3)


if __name__ == "__main__":
    unittest.main()
