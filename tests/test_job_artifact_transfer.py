import base64
import hashlib
import io
import json
import shlex
import stat
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands.jobs_runtime import cmd_job_artifact_get
from sandbox.core import _remote
from sandbox.transports.artifact_transfer import (
    ArtifactTransferError,
    REMOTE_ARTIFACT_PAGE_BYTES,
    decode_artifact_page,
    download_artifact_file,
)
from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError


JOB_ID = "a" * 32
ARTIFACT_ID = "report-zip"
# Synthetic marker. A ZIP can produce credential-shaped text in standard base64.
MARKER = "AKIA" + "0" * 16


def artifact_metadata(payload):
    return {"artifact_id": ARTIFACT_ID, "size_bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(), "status": "available"}


def artifact_page(payload, offset, max_bytes):
    data = payload[offset:offset + max_bytes]
    next_offset = offset + len(data)
    return {**artifact_metadata(payload), "ok": True, "job_id": JOB_ID, "offset": offset,
            "encoding": "base64", "data": base64.b64encode(data).decode(), "bytes_read": len(data),
            "next_offset": next_offset, "has_more": next_offset < len(payload)}


class JobArtifactTransferTests(unittest.TestCase):
    def test_remote_file_download_preserves_zip_bytes_and_inline_redaction(self):
        member = base64.b64decode(MARKER, validate=True) + bytes(range(256)) * 4100
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("restored.bin", member)
        payload = output.getvalue()
        offsets = []

        def read(_remote_record, command, *, timeout):
            argv = shlex.split(command)
            if argv[1] == "job-artifacts":
                reply = {"ok": True, "artifacts": [artifact_metadata(payload)]}
            else:
                offset = int(argv[argv.index("--offset") + 1])
                page_limit = int(argv[argv.index("--max-bytes") + 1])
                offsets.append((offset, page_limit))
                reply = artifact_page(payload, offset, page_limit)
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(_remote, "remote_sb_path", return_value="/fixture/sb"), \
                patch.object(_remote, "get_remote", return_value={"provisioned": True}), \
                patch.object(_remote, "ssh_run", side_effect=read):
            target = Path(tmp) / "download.zip"
            args = SimpleNamespace(remote="fixture", job_id=JOB_ID, artifact_id=ARTIFACT_ID,
                                   offset=0, max_bytes=1_048_576, output_file=str(target), json=True)
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                cmd_job_artifact_get({}, args)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertTrue(target.read_bytes() == payload)
            with zipfile.ZipFile(target) as archive:
                self.assertIsNone(archive.testzip())
                self.assertTrue(archive.read("restored.bin") == member)
            self.assertEqual(offsets, [(offset, REMOTE_ARTIFACT_PAGE_BYTES)
                                       for offset in range(0, len(payload), REMOTE_ARTIFACT_PAGE_BYTES)])

            args.output_file = None
            args.max_bytes = REMOTE_ARTIFACT_PAGE_BYTES
            inline = io.StringIO()
            with redirect_stdout(inline):
                cmd_job_artifact_get({}, args)
            data = json.loads(inline.getvalue())["data"]
            self.assertTrue(MARKER not in data and "[REDACTED]" in data)

    def test_failed_page_keeps_controller_output_out_of_diagnostics(self):
        transport = RemoteJobTransport(
            deploy=None, remote_lookup=lambda _: {"provisioned": True},
            ssh_run=lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, MARKER, MARKER))
        with self.assertRaisesRegex(RemoteJobTransportError, "remote artifact chunk read failed") as caught:
            transport.artifact_file_chunk("fixture", JOB_ID, ARTIFACT_ID, offset=0, max_bytes=1,
                                          size_bytes=1, sha256="0" * 64)
        self.assertTrue(MARKER not in json.dumps(caught.exception.to_payload()))

    def test_page_rejects_malformed_or_unbound_data(self):
        payload = b"file"
        expected = {"job_id": JOB_ID, "artifact_id": ARTIFACT_ID, "offset": 0,
                    "max_bytes": 3, "size_bytes": len(payload), "sha256": artifact_metadata(payload)["sha256"]}
        page = artifact_page(payload, 0, 3)
        self.assertEqual(decode_artifact_page(json.dumps(page), **expected), b"fil")
        for field, value in (
            ("job_id", "b" * 32), ("artifact_id", "other"), ("status", "expired"),
            ("offset", False), ("encoding", "utf8"), ("bytes_read", 2),
            ("size_bytes", 5), ("sha256", "0" * 64), ("next_offset", 2),
            ("has_more", 1), ("data", "*!_$"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ArtifactTransferError, "artifact chunk"):
                decode_artifact_page(json.dumps({**page, field: value}), **expected)
        for raw in (MARKER + "\n" + json.dumps(page), " " * 1_048_576):
            with self.assertRaisesRegex(ArtifactTransferError, "artifact chunk") as caught:
                decode_artifact_page(raw, **expected)
            self.assertTrue(MARKER not in str(caught.exception))

    def test_empty_file_still_reads_the_retained_artifact(self):
        metadata = artifact_metadata(b"")
        page = artifact_page(b"", 0, 3)
        requests = []

        def fetch(offset):
            requests.append(offset)
            return decode_artifact_page(json.dumps(page), job_id=JOB_ID, artifact_id=ARTIFACT_ID,
                                        offset=offset, max_bytes=3, size_bytes=0, sha256=metadata["sha256"])

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "empty"
            download_artifact_file(target, metadata, fetch)
            self.assertEqual(target.read_bytes(), b"")
            self.assertEqual(requests, [0])
