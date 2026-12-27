"""Regression tests for generic v2 push-local layer-delta transfer and blob caching."""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.core import _remote
from sandbox.hosting import blob_delta, chunk_upload, local_images
from sandbox.resources import storage_floor as sf
from sandbox.transports import chunk_failures, chunk_local_images, remote_local_images
from tests.subprocess_support import run_test_process, synthetic_environment
from tests.test_remote_local_images import local_chunk_program


def _build_oci_tar(
    archive: Path,
    layers: list[tuple[str, bytes]],
    *,
    pax_long_member: bool = False,
) -> tuple[dict, dict, str, int]:
    """Create a real containerd-style OCI save tar (`manifest.json`, `index.json`, `oci-layout`)."""
    blobs: dict[str, bytes] = {}
    diff_ids: list[str] = []
    manifest_layers: list[dict] = []
    layer_paths: list[str] = []
    for _label, payload in layers:
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        blobs[digest] = payload
        diff_ids.append(digest)
        manifest_layers.append({"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": digest, "size": len(payload)})
        layer_paths.append("blobs/sha256/" + digest[7:])

    config_doc = {
        "architecture": "amd64",
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": diff_ids},
    }
    config_bytes = json.dumps(config_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    config_digest = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
    blobs[config_digest] = config_bytes

    oci_manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": config_digest,
            "size": len(config_bytes),
        },
        "layers": manifest_layers,
    }
    oci_manifest_bytes = json.dumps(oci_manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    oci_manifest_digest = "sha256:" + hashlib.sha256(oci_manifest_bytes).hexdigest()
    blobs[oci_manifest_digest] = oci_manifest_bytes

    index_doc = {
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": oci_manifest_digest,
                "size": len(oci_manifest_bytes),
                "platform": {"architecture": "amd64", "os": "linux"},
                "annotations": {"io.containerd.image.name": "webapp:test"},
            }
        ],
    }
    manifest_json = [
        {
            "Config": "blobs/sha256/" + config_digest[7:],
            "RepoTags": ["webapp:test"],
            "Layers": layer_paths,
        }
    ]
    oci_layout = {"imageLayoutVersion": "1.0.0"}

    def _add_dir(tar: tarfile.TarFile, name: str):
        info = tarfile.TarInfo(name)
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        tar.addfile(info)

    def _add_file(tar: tarfile.TarFile, name: str, data: bytes, *, pax: dict[str, str] | None = None):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o644
        if pax:
            info.pax_headers = pax
        tar.addfile(info, io.BytesIO(data))

    with tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as tar:
        _add_dir(tar, "blobs")
        _add_dir(tar, "blobs/sha256")
        for idx, dgst in enumerate(sorted(blobs)):
            pax = {"comment": "x" * 200} if (pax_long_member and idx == 0) else None
            _add_file(tar, "blobs/sha256/" + dgst[7:], blobs[dgst], pax=pax)
        _add_file(tar, "index.json", json.dumps(index_doc, separators=(",", ":")).encode("utf-8"))
        _add_file(tar, "manifest.json", json.dumps(manifest_json, separators=(",", ":")).encode("utf-8"))
        _add_file(tar, "oci-layout", json.dumps(oci_layout, separators=(",", ":")).encode("utf-8"))
    archive.chmod(0o600)

    archive_sha, archive_size = local_images.file_sha256(archive)
    layers_digest = local_images.canonical_digest(diff_ids)
    receipt = local_images.seal_receipt({
        "schema": local_images.RECEIPT_SCHEMA_V2,
        "project": "webapp",
        "environment": "production",
        "compose_project": "sandbox-host-webapp-production",
        "commit": "1" * 40,
        "source_revision": "1" * 40,
        "source_root_relative": ".",
        "platform": "linux/amd64",
        "built_at": "2026-12-09T00:00:00Z",
        "builder": {"engine_platform": "linux/amd64", "engine_version": "29.0.0", "compose_version": "2.30.0"},
        "build_config_digest": local_images.canonical_digest({"web": "sha256:" + "d" * 64}),
        "services": {
            "web": {
                "role": "primary",
                "image": "webapp:test",
                "build_digest": "sha256:" + "d" * 64,
                "source": "built",
                "artifact": "image-1",
            }
        },
        "artifacts": {
            "image-1": {
                "refs": ["webapp:test"],
                "image_id": config_digest,
                "builder_image_id": config_digest,
                "manifest_digest": oci_manifest_digest,
                "config_digest": config_digest,
                "layers_digest": layers_digest,
                "platform": "linux/amd64",
            }
        },
        "bundles": {
            "bundle-1": {
                "archive": archive.name,
                "archive_sha256": archive_sha,
                "archive_bytes": archive_size,
                "members": ["image-1"],
            }
        },
    })
    observation = {
        "engine": "linux/amd64",
        "images": {
            "webapp:test": {
                "present": True,
                "id": config_digest,
                "layers_digest": layers_digest,
                "platform": "linux/amd64",
            }
        },
    }
    return receipt, observation, archive_sha, archive_size


class _DeltaHarness:
    """Isolated local subprocess harness simulating SSH + Docker + reservation ledger."""

    def __init__(self, tmp_dir: Path, *, chunk_bytes: int = 65536, docker_script_extra: str = ""):
        self.tmp = tmp_dir
        self.home = tmp_dir / "home"
        self.engine = self.home / "runtime" / "host-local-images"
        self.store = self.home / "runtime" / "storage"
        self.deploy_src = self.home / "deploy-src"
        self.bin_dir = tmp_dir / "bin"
        self.loads_log = tmp_dir / "docker-loads.jsonl"
        for d in (self.home, self.home / "runtime", self.engine, self.store, self.deploy_src, self.bin_dir):
            d.mkdir(parents=True, mode=0o700, exist_ok=True)
        (self.engine / "engine.lock").touch(mode=0o600)
        (self.engine / "load-fence.lock").touch(mode=0o600)
        self.chunk_bytes = chunk_bytes
        self.current_observation = {"engine": "linux/amd64", "images": {}}
        self.post_load_observation = None
        self.load_archive_calls: list[dict] = []

        self.fake_docker = self.bin_dir / "docker"
        self.fake_docker.write_text(f"""#!{sys.executable}
import hashlib, json, sys
if sys.argv[1:3] == ['image', 'load']:
    data = sys.stdin.buffer.read()
    with open({str(self.loads_log)!r}, 'a') as f:
        f.write(json.dumps({{'bytes': len(data), 'sha256': 'sha256:' + hashlib.sha256(data).hexdigest()}}) + '\\n')
    {docker_script_extra}
    sys.exit(0)
sys.exit(1)
""")
        self.fake_docker.chmod(0o755)
        self.env = synthetic_environment({
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "HOME": str(self.home),
            "SANDBOX_HOME": str(self.home),
        })

    def reads_ledger(self) -> list[dict]:
        ledger = self.store / "reservations.json"
        if not ledger.exists():
            return []
        return json.loads(ledger.read_text())

    def docker_loads(self) -> list[dict]:
        if not self.loads_log.exists():
            return []
        return [json.loads(line) for line in self.loads_log.read_text().splitlines() if line.strip()]

    @contextmanager
    def active(self):
        real_popen = subprocess.Popen

        def fake_ssh(entry, command, timeout=30, input_data=None):
            if command == "docker info --format '{{.ID}}'":
                return SimpleNamespace(returncode=0, stdout="daemon-id-1\n", stderr="")
            argv = shlex.split(command)
            if argv and argv[0] == "python3":
                argv[0] = sys.executable
                # Patch os.statvfs inside inline admission scripts cleanly without global side effects.
                if len(argv) >= 3 and argv[1] == "-c":
                    argv[2] = (
                        "import os\nfrom types import SimpleNamespace\n"
                        "os.statvfs = lambda _p: SimpleNamespace(f_bavail=10**12, f_frsize=1)\n"
                        + argv[2]
                    )
            return run_test_process(argv, input=input_data, capture_output=True, text=True, timeout=timeout, env=self.env)

        class LocalConn:
            def __init__(_s, entry, streams, remaining, cancelled):
                pass
            def __enter__(_s):
                return _s
            def __exit__(_s, *a):
                return False
            @contextmanager
            def channel(_s, command):
                argv = shlex.split(command)
                if argv[0] == "python3":
                    argv[0] = sys.executable
                yield argv

        def local_popen(argv, *args, **kwargs):
            if isinstance(argv, list) and argv and argv[0] == "python3":
                argv = [sys.executable, *argv[1:]]
            kwargs["env"] = self.env
            return real_popen(argv, *args, **kwargs)

        def fake_ssh_args(_entry, cmd, **_kw):
            return shlex.split(cmd)

        def fake_observe(_remote_name, _receipt, **_kw):
            return self.current_observation

        orig_load_archive = remote_local_images.load_archive
        def wrapped_load_archive(*args, **kwargs):
            self.load_archive_calls.append({"has_delta_plan": "delta_plan" in kwargs, "delta_plan": kwargs.get("delta_plan")})
            res = orig_load_archive(*args, **kwargs)
            if self.post_load_observation is not None:
                self.current_observation = self.post_load_observation
            return res

        @contextmanager
        def local_lease(*_args, **_kwargs):
            lock_fd = os.open(str(self.engine / "engine.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield SimpleNamespace(require=lambda: None, lost=lambda: False)
            finally:
                os.close(lock_fd)

        with patch.object(_remote, "resolve_sandbox_home", return_value=str(self.home)), \
             patch.object(remote_local_images._remote, "resolve_sandbox_home", return_value=str(self.home)), \
             patch.object(_remote, "ssh_run", side_effect=fake_ssh), \
             patch.object(remote_local_images._remote, "ssh_run", side_effect=fake_ssh), \
             patch.object(sf, "ssh_run", side_effect=fake_ssh), \
             patch.object(remote_local_images._remote, "ssh_command_args", side_effect=fake_ssh_args), \
             patch.object(_remote, "ssh_command_args", side_effect=fake_ssh_args), \
             patch.object(chunk_local_images, "UploadConnections", LocalConn), \
             patch.object(chunk_local_images, "PROGRAM", local_chunk_program(chunk_local_images.PROGRAM)), \
             patch.object(chunk_local_images.subprocess, "Popen", side_effect=local_popen), \
             patch.object(local_images.subprocess, "Popen", side_effect=local_popen), \
             patch.object(remote_local_images, "target_image_lease", side_effect=local_lease), \
             patch.object(remote_local_images, "observe", side_effect=fake_observe), \
             patch.object(remote_local_images, "publish", return_value="sha256:" + "e" * 64), \
             patch.object(remote_local_images, "load_archive", side_effect=wrapped_load_archive), \
             patch.object(chunk_local_images, "CHUNK_BYTES", self.chunk_bytes):
            yield


def _write_receipt(path: Path, receipt: dict) -> Path:
    path.write_text(json.dumps(receipt))
    path.chmod(0o600)
    return path


class TarLayoutAndPlanTests(unittest.TestCase):
    def test_pax_headers_and_metadata_reconstruct_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "bundle-1.tar"
            layer_a = os.urandom(90000)
            layer_b = os.urandom(75000)
            receipt, _obs, orig_sha, orig_size = _build_oci_tar(
                archive, [("a", layer_a), ("b", layer_b)], pax_long_member=True
            )
            local_images.bundle_identities(archive, receipt["artifacts"])

            analysis = blob_delta.analyze_bundle(archive)
            self.assertEqual(analysis["archive_bytes"], orig_size)
            self.assertEqual(analysis["archive_sha256"], orig_sha)
            digests = {b["digest"] for b in analysis["blobs"]}
            self.assertEqual(len(digests), 2)

            first_digest = analysis["blobs"][0]["digest"]
            plan = blob_delta.build_delta_plan(analysis, {first_digest})
            self.assertEqual(plan["cached_blobs"], 1)
            self.assertEqual(plan["upload_blobs"], 1)
            self.assertEqual(plan["archive_bytes"], orig_size)

            # Reconstruct using literal/upload slices + cached digest lookup and confirm exact SHA-256.
            blob_map = {b["digest"]: (b["offset"], b["bytes"]) for b in analysis["blobs"]}
            rebuilt = bytearray()
            raw = archive.read_bytes()
            sparse_pos = 0
            sparse_buf = bytearray()
            for off, ln in plan["source_ranges"]:
                sparse_buf.extend(raw[off : off + ln])
            for seg in plan["segments"]:
                if seg["kind"] in ("literal", "upload_blob"):
                    rebuilt.extend(sparse_buf[sparse_pos : sparse_pos + seg["bytes"]])
                    sparse_pos += seg["bytes"]
                else:
                    off, ln = blob_map[seg["digest"]]
                    rebuilt.extend(raw[off : off + ln])
            self.assertEqual(sparse_pos, len(sparse_buf))
            self.assertEqual(len(rebuilt), orig_size)
            self.assertEqual("sha256:" + hashlib.sha256(bytes(rebuilt)).hexdigest(), orig_sha)

    def test_chunk_source_ranges_splits_and_validates(self):
        ranges = [(10, 50), (100, 100)]
        self.assertEqual(blob_delta.chunk_source_ranges(ranges, 0, 50), [(10, 50)])
        self.assertEqual(blob_delta.chunk_source_ranges(ranges, 20, 60), [(30, 30), (100, 30)])
        self.assertEqual(blob_delta.chunk_source_ranges(ranges, 50, 100), [(100, 100)])
        with self.assertRaises(ValueError):
            blob_delta.chunk_source_ranges(ranges, 0, 200)
        with self.assertRaises(ValueError):
            blob_delta.chunk_source_ranges(ranges, -1, 10)


class EndToEndDeltaFlowTests(unittest.TestCase):
    def test_two_push_delta_cycle_and_resumable_interrupted_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            base_layer = b"BASE-LAYER-" * 9000  # 99 KB (> 64 KB threshold)
            app_v1 = b"APP-V1-" * 14000       # 98 KB
            app_v2 = b"APP-V2-" * 14000       # 98 KB (changed)

            receipt1_path = tmp_path / "r1" / "receipt.json"
            receipt1_path.parent.mkdir(mode=0o700)
            archive1 = receipt1_path.parent / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(archive1, [("base", base_layer), ("app", app_v1)])
            _write_receipt(receipt1_path, r1)

            receipt2_path = tmp_path / "r2" / "receipt.json"
            receipt2_path.parent.mkdir(mode=0o700)
            archive2 = receipt2_path.parent / "bundle-1.tar"
            r2, obs2, sha2, size2 = _build_oci_tar(archive2, [("base", base_layer), ("app", app_v2)], pax_long_member=True)
            _write_receipt(receipt2_path, r2)

            entry = {"provisioned": True, "storage_floor_gb": 1}
            with harness.active():
                # Push 1: cold cache seeds blobs
                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                res1 = remote_local_images.push_receipt(
                    "local", receipt1_path, timeout=60, artifact_timeout=30,
                    machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                )
                self.assertEqual(res1["upload"]["transfer_mode"], "full")
                self.assertEqual(res1["upload"]["cached_blobs"], 0)
                self.assertEqual(res1["upload"]["uploaded_blobs"], 2)
                self.assertTrue(res1["upload"]["blob_cache_committed"])
                self.assertEqual(harness.docker_loads()[0], {"bytes": size1, "sha256": sha1})

                base_digest = "sha256:" + hashlib.sha256(base_layer).hexdigest()
                cached_base = harness.engine / "blobs" / "sha256" / base_digest[7:]
                self.assertTrue(cached_base.is_file())
                self.assertEqual(stat.S_IMODE(cached_base.stat().st_mode), 0o600)

                # Push 2: warm cache hits base_layer cleanly and sends only changed app_v2 + headers
                harness.current_observation = obs1
                harness.post_load_observation = obs2
                res2 = remote_local_images.push_receipt(
                    "local", receipt2_path, timeout=60, artifact_timeout=30,
                    machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                )
                self.assertEqual(res2["upload"]["transfer_mode"], "delta")
                self.assertEqual(res2["upload"]["cached_blobs"], 1)
                self.assertEqual(res2["upload"]["uploaded_blobs"], 1)
                self.assertEqual(res2["upload"]["cached_bytes"], len(base_layer))
                self.assertEqual(res2["upload"]["delta_saved_bytes"], len(base_layer))
                self.assertLess(res2["upload"]["uploaded_bytes"], size2 - len(base_layer) + 16384)
                self.assertEqual(harness.docker_loads()[1], {"bytes": size2, "sha256": sha2})
                self.assertEqual(harness.reads_ledger(), [])

            # Resumable interrupted delta push: kill after 1st chunk finishes, resume skips verified chunk + cached blob
            archive3_dir = tmp_path / "r3"
            archive3_dir.mkdir(mode=0o700)
            archive3 = archive3_dir / "bundle-1.tar"
            app_v3 = b"APP-V3-" * 20000  # 140 KB sparse payload -> 3 x 64 KB chunks
            r3, obs3, sha3, size3 = _build_oci_tar(archive3, [("base", base_layer), ("app", app_v3)])
            _write_receipt(archive3_dir / "receipt.json", r3)
            with harness.active():
                analysis3 = blob_delta.analyze_bundle(archive3)
                present = remote_local_images._probe_remote_blobs({}, [{"digest": b["digest"], "bytes": b["bytes"]} for b in analysis3["blobs"]])
                plan3 = blob_delta.build_delta_plan(analysis3, present)
                self.assertGreaterEqual(plan3["cached_blobs"], 1)
                bundle3 = r3["bundles"]["bundle-1"]
                ctx3 = {
                    "schema": 1, "machine_identity": "m1", "registered_host_digest": "sha256:" + "1" * 64,
                    "project": "webapp", "environment": "production", "receipt_digest": r3["receipt_digest"],
                    "bundle_digest": bundle3["archive_sha256"], "archive_bytes": bundle3["archive_bytes"],
                }
                orig_stream = local_images.stream_archive
                stream_calls = 0
                def interrupt_after_one(*a, **kw):
                    nonlocal stream_calls
                    stream_calls += 1
                    if stream_calls == 2:
                        raise remote_local_images.RemoteLocalImageError("local_images_transfer_unknown")
                    return orig_stream(*a, **kw)
                res_3a = remote_local_images._storage_admission(entry, r3, {"images": {}})
                with patch.object(local_images, "stream_archive", side_effect=interrupt_after_one):
                    with self.assertRaises(remote_local_images.RemoteLocalImageError):
                        remote_local_images.load_archive(
                            "local", archive3, bundle3, timeout=30, entry=entry,
                            reservation_id=res_3a, resume_context=ctx3, upload_streams=1, delta_plan=plan3,
                        )
                # Ensure partial chunk exists in chunks/<mid>/ and resume reuses it under a fresh reservation.
                res_3b = remote_local_images._storage_admission(entry, r3, {"images": {}})
                resumed = remote_local_images.load_archive(
                    "local", archive3, bundle3, timeout=30, entry=entry,
                    reservation_id=res_3b, resume_context=ctx3, upload_streams=1, delta_plan=plan3,
                )
                self.assertGreater(resumed["resumed_bytes"], 0)
                self.assertEqual(resumed["transfer_mode"], "delta")
                self.assertEqual(resumed["cached_bytes"], len(base_layer))
                self.assertEqual(harness.docker_loads()[-1], {"bytes": size3, "sha256": sha3})


class FallbackAndSecurityTests(unittest.TestCase):
    def test_corrupt_cached_blob_at_probe_and_toctou_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            base_layer = b"BASE-CORRUPT-" * 8000
            app_layer = b"APP-CORRUPT-" * 8000

            r1_dir = tmp_path / "r1"
            r1_dir.mkdir(mode=0o700)
            a1 = r1_dir / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(a1, [("base", base_layer), ("app", app_layer)])
            _write_receipt(r1_dir / "receipt.json", r1)

            entry = {"provisioned": True, "storage_floor_gb": 1}
            base_digest = "sha256:" + hashlib.sha256(base_layer).hexdigest()
            with harness.active():
                # 1. Plant corrupt bytes BEFORE probe -> probe skips it cleanly, upload seeds valid blob
                sha_dir = harness.engine / "blobs" / "sha256"
                (harness.engine / "blobs").mkdir(mode=0o700)
                sha_dir.mkdir(mode=0o700)
                bad_blob = sha_dir / base_digest[7:]
                bad_blob.write_bytes(b"X" * len(base_layer))
                bad_blob.chmod(0o600)

                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                res1 = remote_local_images.push_receipt(
                    "local", r1_dir / "receipt.json", timeout=60, artifact_timeout=30,
                    machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                )
                self.assertEqual(res1["upload"]["cached_blobs"], 0)
                self.assertEqual(bad_blob.read_bytes(), base_layer)

                # 2. TOCTOU: corrupt cached blob AFTER probe returns present -> pre-load reject + full fallback
                orig_probe = remote_local_images._probe_remote_blobs
                def probe_then_corrupt(*args, **kwargs):
                    present = orig_probe(*args, **kwargs)
                    bad_blob.write_bytes(b"Z" * len(base_layer))
                    bad_blob.chmod(0o600)
                    return present

                r2_dir = tmp_path / "r2"
                r2_dir.mkdir(mode=0o700)
                a2 = r2_dir / "bundle-1.tar"
                app_v2 = b"APP-V2-NEW-" * 8000
                r2, obs2, sha2, size2 = _build_oci_tar(a2, [("base", base_layer), ("app", app_v2)])
                _write_receipt(r2_dir / "receipt.json", r2)

                harness.current_observation = obs1
                harness.post_load_observation = obs2
                with patch.object(remote_local_images, "_probe_remote_blobs", side_effect=probe_then_corrupt):
                    res2 = remote_local_images.push_receipt(
                        "local", r2_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
                self.assertEqual(res2["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res2["upload"]["fallback_reason"], "cached_blob_mismatch")
                self.assertEqual(harness.docker_loads()[-1], {"bytes": size2, "sha256": sha2})
                self.assertEqual(harness.reads_ledger(), [])
                self.assertFalse((harness.engine / "load-unverified").exists())
                self.assertEqual(list((harness.engine / "chunks").iterdir()), [])

    def test_reassembly_mismatch_and_unsupported_runtime_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            layer = b"LAYER-DATA-" * 9000
            r_dir = tmp_path / "r1"
            r_dir.mkdir(mode=0o700)
            a1 = r_dir / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(a1, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)
            entry = {"provisioned": True, "storage_floor_gb": 1}

            with harness.active():
                # 1. Explicit remote_control_protocol=33 skips delta cleanly and reports full_fallback
                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                res_old = remote_local_images.push_receipt(
                    "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                    machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2,
                    entry=entry, remote_control_protocol=33,
                )
                self.assertEqual(res_old["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_old["upload"]["fallback_reason"], "remote_runtime_unsupported")
                self.assertEqual(harness.docker_loads()[-1], {"bytes": size1, "sha256": sha1})

                # 2. First call raises reassembly_hash_mismatch with load=not_started -> falls back once
                calls = [0]
                real_load_archive = remote_local_images.load_archive
                def fail_reassembly(*args, **kwargs):
                    calls[0] += 1
                    if calls[0] == 1 and "delta_plan" in kwargs:
                        sf.release_storage_reservation(str(harness.store), kwargs["reservation_id"])
                        raise remote_local_images.RemoteLocalImageError(
                            "local_images_reassembly_hash_mismatch",
                            failure={
                                "phase": "bundle_verify",
                                "values": {},
                                "effects": {"cache": "removed", "load": "not_started", "reservation": "released"},
                            },
                        )
                    return real_load_archive(*args, **kwargs)

                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                with patch.object(remote_local_images, "load_archive", side_effect=fail_reassembly):
                    res_re = remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
                self.assertEqual(res_re["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_re["upload"]["fallback_reason"], "reassembly_hash_mismatch")
                self.assertEqual(calls[0], 2)
                self.assertEqual(harness.reads_ledger(), [])

                # 3. Old schema-1 coordinator refusing schema-2 manifest -> delta_protocol_unsupported fallback
                with patch.object(
                    remote_local_images, "_probe_remote_blobs", return_value=set()
                ):
                    orig_chunks = chunk_local_images.load_chunks
                    seen_schemas = []
                    def reject_schema2(*args, **kwargs):
                        seen_schemas.append("delta_plan" in kwargs)
                        if "delta_plan" in kwargs:
                            sf.release_storage_reservation(str(harness.store), args[3])
                            raise remote_local_images.RemoteLocalImageError(
                                "local_images_delta_protocol_unsupported",
                                failure={"phase": "coordinator_setup", "values": {}, "effects": {"cache": "unchanged", "load": "not_started", "reservation": "released"}},
                            )
                        return orig_chunks(*args, **kwargs)
                    harness.current_observation = {"engine": "linux/amd64", "images": {}}
                    harness.post_load_observation = obs1
                    with patch.object(chunk_local_images, "load_chunks", side_effect=reject_schema2):
                        res_proto = remote_local_images.push_receipt(
                            "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                            machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                        )
                self.assertEqual(seen_schemas, [True, False])
                self.assertEqual(res_proto["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_proto["upload"]["fallback_reason"], "remote_runtime_unsupported")

    def test_security_tampering_refuses_closed_without_fallback(self):
        layer = b"SEC-LAYER-" * 8000
        digest = "sha256:" + hashlib.sha256(layer).hexdigest()
        entry = {"provisioned": True, "storage_floor_gb": 1}

        for defect in ("symlink", "mode", "hardlink", "dir_mode"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                harness = _DeltaHarness(tmp_path)
                blobs_dir = harness.engine / "blobs"
                sha_dir = blobs_dir / "sha256"
                blobs_dir.mkdir(mode=0o700)
                sha_dir.mkdir(mode=0o700)

                r_dir = tmp_path / "r"
                r_dir.mkdir(mode=0o700)
                archive = r_dir / "bundle-1.tar"
                r1, _obs1, _sha, _sz = _build_oci_tar(archive, [("layer", layer)])
                _write_receipt(r_dir / "receipt.json", r1)

                target = sha_dir / digest[7:]
                if defect == "symlink":
                    outside = tmp_path / "outside"
                    outside.write_bytes(layer)
                    target.symlink_to(outside)
                elif defect == "mode":
                    target.write_bytes(layer)
                    target.chmod(0o644)
                elif defect == "hardlink":
                    other = tmp_path / "other"
                    other.write_bytes(layer)
                    other.chmod(0o600)
                    os.link(other, target)
                elif defect == "dir_mode":
                    target.write_bytes(layer)
                    target.chmod(0o600)
                    sha_dir.chmod(0o755)

                with harness.active():
                    harness.current_observation = {"engine": "linux/amd64", "images": {}}
                    with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised:
                        remote_local_images.push_receipt(
                            "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                            machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                        )
                self.assertEqual(raised.exception.code, "local_images_unsafe_blob_cache")
                self.assertEqual(harness.docker_loads(), [])
                self.assertEqual(harness.reads_ledger(), [])

    def test_post_probe_hardlink_and_commit_tamper_refuse_closed_and_reassembly_cleans_plan(self):
        layer = b"HARDLINK-TOCTOU-" * 7000
        digest = "sha256:" + hashlib.sha256(layer).hexdigest()
        entry = {"provisioned": True, "storage_floor_gb": 1}

        # 1. Hardlink created AFTER probe must refuse closed with unsafe_blob_cache (never fallback).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            blobs_dir = harness.engine / "blobs"
            sha_dir = blobs_dir / "sha256"
            targets_dir = blobs_dir / "targets"
            blobs_dir.mkdir(mode=0o700)
            sha_dir.mkdir(mode=0o700)
            targets_dir.mkdir(mode=0o700)
            cached = sha_dir / digest[7:]
            cached.write_bytes(layer)
            cached.chmod(0o600)
            tfile = targets_dir / f"{blob_delta.target_key('webapp', 'production')}.json"
            tfile.write_text(json.dumps({
                "schema": 1,
                "project": "webapp",
                "environment": "production",
                "receipts": [{"receipt_digest": "sha256:" + "0" * 64, "updated_at": int(time.time()), "blobs": [digest]}],
            }))
            tfile.chmod(0o600)

            r_dir = tmp_path / "r_hl"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, _obs1, _sha1, _sz1 = _build_oci_tar(archive, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)

            orig_probe = remote_local_images._probe_remote_blobs
            def probe_then_hardlink(*args, **kwargs):
                present = orig_probe(*args, **kwargs)
                os.link(cached, tmp_path / "extra-link")
                return present

            with harness.active(), patch.object(remote_local_images, "_probe_remote_blobs", side_effect=probe_then_hardlink):
                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised:
                    remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
            self.assertEqual(raised.exception.code, "local_images_unsafe_blob_cache")
            self.assertEqual(harness.docker_loads(), [])
            self.assertEqual(harness.reads_ledger(), [])

        # 2. Direct coordinator reassembly_hash_mismatch deletes abandoned schema-2 chunk plan cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            blobs_dir = harness.engine / "blobs"
            sha_dir = blobs_dir / "sha256"
            blobs_dir.mkdir(mode=0o700)
            sha_dir.mkdir(mode=0o700)
            cached = sha_dir / digest[7:]
            cached.write_bytes(layer)
            cached.chmod(0o600)

            r_dir = tmp_path / "r_re"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, _obs1, _sha1, _sz1 = _build_oci_tar(archive, [("layer", layer)])
            analysis = blob_delta.analyze_bundle(archive)
            plan = blob_delta.build_delta_plan(analysis, {digest})
            ctx = {
                "schema": 1, "machine_identity": "m1", "registered_host_digest": "sha256:" + "1" * 64,
                "project": "webapp", "environment": "production", "receipt_digest": r1["receipt_digest"],
                "bundle_digest": "sha256:" + "f" * 64,  # Force reassembly mismatch while sparse chunks + cached blob match.
                "archive_bytes": plan["archive_bytes"],
            }
            with harness.active():
                res_id = remote_local_images._storage_admission(entry, r1, {"images": {}})
                with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised:
                    chunk_local_images.load_chunks(
                        {}, archive, ctx, res_id, timeout=30, streams=1, delta_plan=plan,
                    )
            self.assertEqual(raised.exception.code, "local_images_reassembly_hash_mismatch")
            self.assertEqual(raised.exception.failure["effects"]["cache"], "removed")
            self.assertEqual(raised.exception.failure["effects"]["reservation"], "released")
            self.assertEqual(harness.reads_ledger(), [])
            self.assertEqual(list((harness.engine / "chunks").iterdir()), [])

        # 3. commit_blob_cache_target refuses closed on tampered dest_path and oversized target JSON.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            blobs_root = harness.engine / "blobs"
            sha_dir = blobs_root / "sha256"
            staging_dir = blobs_root / "staging"
            targets_dir = blobs_root / "targets"
            for d in (blobs_root, sha_dir, staging_dir, targets_dir):
                d.mkdir(mode=0o700)
            (staging_dir / digest[7:]).write_bytes(layer)
            (staging_dir / digest[7:]).chmod(0o600)
            dest = sha_dir / digest[7:]
            dest.write_bytes(b"tampered")
            dest.chmod(0o644)

            with harness.active():
                with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised:
                    remote_local_images._commit_blob_cache_target(
                        {}, project="webapp", environment="production",
                        receipt_digest="sha256:" + "a" * 64, blob_digests=[digest],
                    )
            self.assertEqual(raised.exception.code, "local_images_unsafe_blob_cache")

            # Clean staging/dest and plant oversized targets JSON (> 262144 bytes).
            (staging_dir / digest[7:]).unlink()
            dest.unlink()
            tfile = targets_dir / f"{blob_delta.target_key('webapp', 'production')}.json"
            tfile.write_bytes(b"x" * 262145)
            tfile.chmod(0o600)
            with harness.active():
                with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised_big:
                    remote_local_images._commit_blob_cache_target(
                        {}, project="webapp", environment="production",
                        receipt_digest="sha256:" + "b" * 64, blob_digests=[],
                    )
            self.assertEqual(raised_big.exception.code, "local_images_unsafe_blob_cache")

    def test_analyze_failure_and_oversized_delta_manifest_report_explicit_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            layer = b"EXPLICIT-FALLBACK-" * 8000
            r_dir = tmp_path / "r"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(archive, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)
            entry = {"provisioned": True, "storage_floor_gb": 1}

            with harness.active():
                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                with patch.object(
                    blob_delta, "analyze_bundle",
                    side_effect=local_images.LocalImageError("local_images_archive_invalid", "too many blobs"),
                ):
                    res_an = remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
                self.assertEqual(res_an["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_an["upload"]["fallback_reason"], "bundle_analysis_unavailable")
                self.assertEqual(harness.docker_loads()[-1], {"bytes": size1, "sha256": sha1})

                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                with patch.object(
                    chunk_local_images, "manifest_for_delta",
                    side_effect=remote_local_images.RemoteLocalImageError(
                        "local_images_delta_protocol_unsupported",
                        "delta assembly manifest exceeds 2 MiB limit",
                        failure={
                            "phase": "coordinator_setup",
                            "values": {"cause": "delta_manifest_too_large", "segments": 99999},
                            "effects": {"cache": "unchanged", "load": "not_started", "reservation": "retained"},
                        },
                    ),
                ):
                    res_big = remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
                self.assertEqual(res_big["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_big["upload"]["fallback_reason"], "delta_manifest_too_large")
                self.assertEqual(harness.docker_loads()[-1], {"bytes": size1, "sha256": sha1})


class RetentionAndCleanupTests(unittest.TestCase):
    def test_two_receipt_pinning_ttl_and_byte_cap_and_reconcile(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            blobs_root = tmp_path / "blobs"
            sha_dir = blobs_root / "sha256"
            targets_dir = blobs_root / "targets"
            for d in (blobs_root, sha_dir, targets_dir):
                d.mkdir(mode=0o700)

            now = 1_800_000_000
            def mkblob(tag: bytes, size: int = 1000, mtime: int = now) -> str:
                data = (tag * (size // len(tag) + 1))[:size]
                dgst = "sha256:" + hashlib.sha256(data).hexdigest()
                p = sha_dir / dgst[7:]
                p.write_bytes(data)
                p.chmod(0o600)
                os.utime(p, (mtime, mtime))
                return dgst

            d_old = mkblob(b"old-", 1000, now - 100)
            d_keep1 = mkblob(b"k1-", 1000, now - 50)
            d_keep2 = mkblob(b"k2-", 1000, now - 10)
            d_expired = mkblob(b"exp-", 1000, now - (15 * 86400))
            d_orphan = mkblob(b"orph-", 1000, now - 5)

            tfile = targets_dir / f"{blob_delta.target_key('webapp', 'production')}.json"
            tfile.write_text(json.dumps({
                "schema": 1,
                "project": "webapp",
                "environment": "production",
                "receipts": [
                    {"receipt_digest": "sha256:" + "3" * 64, "updated_at": now - 10, "blobs": [d_keep2]},
                    {"receipt_digest": "sha256:" + "2" * 64, "updated_at": now - 50, "blobs": [d_keep1]},
                    {"receipt_digest": "sha256:" + "1" * 64, "updated_at": now - 100, "blobs": [d_old]},
                    {"receipt_digest": "sha256:" + "0" * 64, "updated_at": now - (15 * 86400), "blobs": [d_expired]},
                ],
            }))
            tfile.chmod(0o600)
            stale_tmp = sha_dir / f".tmp-{'a'*64}-{'b'*32}"
            stale_tmp.write_bytes(b"partial")
            stale_tmp.chmod(0o600)

            res = blob_delta.cleanup_blob_cache(str(blobs_root), now=now)
            self.assertEqual(res["retained_blobs"], 2)
            self.assertEqual(res["retained_bytes"], 2000)
            self.assertFalse(stale_tmp.exists())
            self.assertTrue((sha_dir / d_keep1[7:]).exists())
            self.assertTrue((sha_dir / d_keep2[7:]).exists())
            self.assertFalse((sha_dir / d_old[7:]).exists())
            self.assertFalse((sha_dir / d_expired[7:]).exists())
            self.assertFalse((sha_dir / d_orphan[7:]).exists())

            # Enforce byte cap: non-newest unpinned evicted first, newest/pinned preserved when possible.
            cap_res = blob_delta.cleanup_blob_cache(str(blobs_root), now=now, max_bytes=1000, pin_digests=[d_keep2])
            self.assertEqual(cap_res["retained_blobs"], 1)
            self.assertFalse((sha_dir / d_keep1[7:]).exists())
            self.assertTrue((sha_dir / d_keep2[7:]).exists())

    def test_reconcile_runs_blob_cleanup_and_post_load_enospc_still_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            sha_dir = harness.engine / "blobs" / "sha256"
            (harness.engine / "blobs").mkdir(mode=0o700)
            sha_dir.mkdir(mode=0o700)
            orphan = sha_dir / ("a" * 64)
            orphan.write_bytes(b"unused")
            orphan.chmod(0o600)

            with harness.active():
                ok = remote_local_images._reconcile_reservations({}, {"project": "webapp", "schema": local_images.RECEIPT_SCHEMA_V2, "receipt_digest": "sha256:" + "1" * 64})
            self.assertTrue(ok)
            self.assertFalse(orphan.exists())

        # Post-load ENOSPC during optional blob caching leaves Docker load succeeded and no quarantine
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            layer = b"ENOSPC-LAYER-" * 7000
            r_dir = tmp_path / "r"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(archive, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)

            # Make blobs root enforce 0o700 and inject ENOSPC via os.open wrapper for /blobs/staging/.tmp-.
            with harness.active():
                orig_load = chunk_local_images.PROGRAM
                injected = "import errno,os\n_orig_open=os.open\ndef _fail_tmp_blob(path,*a,**kw):\n if isinstance(path,str) and '/blobs/staging/.tmp-' in path: raise OSError(errno.ENOSPC,'no space')\n return _orig_open(path,*a,**kw)\nos.open=_fail_tmp_blob\n" + orig_load
                with patch.object(chunk_local_images, "PROGRAM", injected):
                    harness.current_observation = {"engine": "linux/amd64", "images": {}}
                    harness.post_load_observation = obs1
                    res = remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2,
                        entry={"provisioned": True, "storage_floor_gb": 1},
                    )
            self.assertEqual(res["loaded"], ["image-1"])
            self.assertEqual(harness.docker_loads(), [{"bytes": size1, "sha256": sha1}])
            self.assertFalse((harness.engine / "load-unverified").exists())
            self.assertEqual(harness.reads_ledger(), [])

    def test_unpublished_load_never_populates_sha256_and_reconcile_sweeps_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            layer = b"UNPUBLISHED-LAYER-" * 7000
            digest = "sha256:" + hashlib.sha256(layer).hexdigest()
            r_dir = tmp_path / "r"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(archive, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)

            with harness.active(), patch.object(
                remote_local_images,
                "publish",
                side_effect=remote_local_images.RemoteLocalImageError("local_images_receipt_publish_unknown"),
            ):
                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised:
                    remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2,
                        entry={"provisioned": True, "storage_floor_gb": 1},
                    )
            self.assertEqual(raised.exception.code, "local_images_receipt_publish_unknown")
            self.assertEqual(harness.docker_loads(), [{"bytes": size1, "sha256": sha1}])
            # Blobs staged after Docker load stay out of blobs/sha256/ until publish succeeds.
            self.assertFalse((harness.engine / "blobs" / "sha256" / digest[7:]).exists())
            self.assertTrue((harness.engine / "blobs" / "staging" / digest[7:]).exists())

            with harness.active():
                ok = remote_local_images._reconcile_reservations(
                    {}, {"project": "webapp", "schema": local_images.RECEIPT_SCHEMA_V2, "receipt_digest": "sha256:" + "2" * 64}
                )
            self.assertTrue(ok)
            self.assertFalse((harness.engine / "blobs" / "staging" / digest[7:]).exists())
            self.assertFalse((harness.engine / "blobs" / "sha256" / digest[7:]).exists())

    def test_probe_timeout_unavailable_eacces_and_post_load_staging_tamper(self):
        layer = b"OPUS-M1-L4-L5-" * 7000
        digest = "sha256:" + hashlib.sha256(layer).hexdigest()
        entry = {"provisioned": True, "storage_floor_gb": 1}

        # M1: _probe_remote_blobs TimeoutExpired & non-security refusal fall back explicitly.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            r_dir = tmp_path / "r"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, obs1, sha1, size1 = _build_oci_tar(archive, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)

            with harness.active():
                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                with patch.object(
                    remote_local_images, "_probe_remote_blobs",
                    side_effect=subprocess.TimeoutExpired(cmd="probe", timeout=60),
                ):
                    res_to = remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=120, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
                self.assertEqual(res_to["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_to["upload"]["fallback_reason"], "blob_probe_timeout")
                self.assertEqual(harness.docker_loads()[-1], {"bytes": size1, "sha256": sha1})

                harness.current_observation = {"engine": "linux/amd64", "images": {}}
                harness.post_load_observation = obs1
                with patch.object(
                    remote_local_images, "_probe_remote_blobs",
                    side_effect=remote_local_images.RemoteLocalImageError(
                        "local_images_chunk_operation_failed",
                        failure={"phase": "blob_probe", "values": {}, "effects": {"cache": "unchanged", "load": "not_started", "reservation": "retained"}},
                    ),
                ):
                    res_op = remote_local_images.push_receipt(
                        "local", r_dir / "receipt.json", timeout=120, artifact_timeout=30,
                        machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                    )
                self.assertEqual(res_op["upload"]["transfer_mode"], "full_fallback")
                self.assertEqual(res_op["upload"]["fallback_reason"], "blob_probe_unavailable")

        # L5: mode 0o000 (EACCES) on dir & blob file maps to unsafe_blob_cache across reconcile/probe/push.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _DeltaHarness(tmp_path)
            blobs_root = harness.engine / "blobs"
            sha_dir = blobs_root / "sha256"
            blobs_root.mkdir(mode=0o700)
            sha_dir.mkdir(mode=0o700)
            bpath = sha_dir / digest[7:]
            bpath.write_bytes(layer)
            bpath.chmod(0o000)
            try:
                with harness.active():
                    with self.assertRaises(remote_local_images.RemoteLocalImageError) as rp:
                        remote_local_images._probe_remote_blobs({}, [{"digest": digest, "bytes": len(layer)}])
                self.assertEqual(rp.exception.code, "local_images_unsafe_blob_cache")

                bpath.chmod(0o600)
                sha_dir.chmod(0o000)
                with harness.active():
                    with self.assertRaises(remote_local_images.RemoteLocalImageError) as rr:
                        remote_local_images._reconcile_reservations(
                            {}, {"project": "webapp", "schema": local_images.RECEIPT_SCHEMA_V2, "receipt_digest": "sha256:" + "3" * 64}
                        )
                self.assertEqual(rr.exception.code, "local_images_unsafe_blob_cache")
            finally:
                if sha_dir.exists():
                    sha_dir.chmod(0o700)
                if bpath.exists():
                    bpath.chmod(0o600)

        # L4: unsafe staging dir created during docker image load fails closed post-load and preserves quarantine.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            blobs_dir = tmp_path / "home" / "runtime" / "host-local-images" / "blobs"
            staging_dir = blobs_dir / "staging"
            extra_script = (
                f"import os\n"
                f"    os.makedirs({str(blobs_dir)!r}, mode=0o700, exist_ok=True)\n"
                f"    os.makedirs({str(staging_dir)!r}, mode=0o755, exist_ok=True)\n"
                f"    os.chmod({str(staging_dir)!r}, 0o755)"
            )
            harness = _DeltaHarness(tmp_path, docker_script_extra=extra_script)
            r_dir = tmp_path / "r"
            r_dir.mkdir(mode=0o700)
            archive = r_dir / "bundle-1.tar"
            r1, _obs1, sha1, size1 = _build_oci_tar(archive, [("layer", layer)])
            _write_receipt(r_dir / "receipt.json", r1)

            try:
                with harness.active():
                    harness.current_observation = {"engine": "linux/amd64", "images": {}}
                    with self.assertRaises(remote_local_images.RemoteLocalImageError) as raised:
                        remote_local_images.push_receipt(
                            "local", r_dir / "receipt.json", timeout=60, artifact_timeout=30,
                            machine_identity="m1", registered_host_digest="sha256:" + "1" * 64, upload_streams=2, entry=entry,
                        )
                self.assertEqual(raised.exception.code, "local_images_unsafe_blob_cache")
                self.assertEqual(raised.exception.failure["effects"]["load"], "completed")
                self.assertTrue(raised.exception.failure["effects"]["quarantine"])
                self.assertTrue((harness.engine / "load-unverified").exists())
                self.assertEqual(harness.docker_loads(), [{"bytes": size1, "sha256": sha1}])
            finally:
                if staging_dir.exists():
                    staging_dir.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
