"""Durable job output costs work in proportion to its chunks, counted and never timed."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.jobs import output as output_module
from sandbox.jobs.models import JobSubmission, OutputQuery, SourceIdentity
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


if __name__ == "__main__":
    unittest.main()
