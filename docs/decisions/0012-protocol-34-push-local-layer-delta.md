---
id: 0012
title: Protocol 34 adds v2 push-local layer-delta transfer and remote blob cache
status: proposed
updated: 2026-12-09
paths:
  - sandbox/hosting/blob_delta.py
  - sandbox/hosting/local_images.py
  - sandbox/hosting/chunk_upload.py
  - sandbox/transports/chunk_failures.py
  - sandbox/transports/chunk_local_images.py
  - sandbox/transports/remote_local_images.py
  - sandbox/commands/hosting.py
  - sandbox/remote_runtime/protocol.py
  - sandbox/remote_runtime/shapes.py
  - sandbox/remote_runtime/control_shapes.json
  - docs/remote-hosting.md
  - tests/test_blob_delta.py
  - tests/test_remote_local_images.py
  - tests/test_hosting.py
---

# 0012: Protocol 34 adds v2 push-local layer-delta transfer and remote blob cache

## Scope & Non-Goals

Extends `sb host image push-local` for `sandbox.host.local-images.v2` bundles so repeat deployments over SSH transfer only tar framing and OCI layer blobs missing from the remote host's verified blob cache, then reassemble and verify the byte-identical archive end-to-end before `docker image load` (idea `af9106e8`).

Non-goals:
- No change to `CONTROL_PROTOCOL_OLDEST_SERVED` (`1`), storage-floor free-space policy, or the full 3x bundle reservation estimate.
- No tunnelled container registry or `skopeo` daemon dependency.
- No remote daemon extraction (`docker save` from daemon store) in this phase; the first push after rollout performs a full upload that populates the remote cache.

## Hard Constraints

- `CONTROL_PROTOCOL_SPOKEN` bumps `33 -> 34` with `control_shapes.json` regenerated via `python -m sandbox.remote_runtime.shapes --write`; `CONTROL_PROTOCOL_OLDEST_SERVED` remains `1`.
- End-to-end trust chain is unchanged: every cached blob (`0o600`, `st_uid == euid`, `st_nlink == 1`, `O_NOFOLLOW`), every uploaded blob, the concatenated sparse stream (`sparse_sha256`), and the full reconstructed archive stream (`archive_bytes` + `bundle_digest`) are SHA-256 verified **before** creating `load-unverified` or starting `docker image load`.
- Security/permission tampering (`unsafe_blob_cache`: symlinks, hardlinks, wrong modes or ownership in `$SANDBOX_HOME/runtime/host-local-images/blobs/`) always refuses closed (`local_images_unsafe_blob_cache`) and never falls back silently.
- Fallback to a full `schema: 1` chunk upload is governed by the CLI compatibility gate (`CONTROL_PROTOCOL_SPOKEN = 34` with spec-061 readiness / `_require_compatible_runtime` refusing `< 34` runtimes on CLI until migrated via `./sb remote service migrate <remote> --confirm`, while older controllers `<= 33` remain served by protocol-34 runtimes via `schema: 1` because `CONTROL_PROTOCOL_OLDEST_SERVED = 1`). Note that `sandbox/commands/hosting.py` relies on that CLI readiness gate rather than passing `remote_control_protocol`; direct transport callers of `push_receipt(..., remote_control_protocol=...)` or hosts failing `PROBE_BLOBS_PROGRAM` / `schema: 2` session negotiation (`remote_runtime_unsupported`), probe timeouts (`blob_probe_timeout`), non-security probe failures (`blob_probe_unavailable`), local un-analyzable bundles (`bundle_analysis_unavailable`), oversized delta manifests (`delta_manifest_too_large`), or pre-load mismatches (`cached_blob_mismatch` / `reassembly_hash_mismatch` with `effects.load == "not_started"`) fall back once to `schema: 1` full upload and report `upload.transfer_mode = "full_fallback"` and `upload.fallback_reason` explicitly in JSON.
- `load-unverified` + mode `0o400` quarantine on `load-fence.lock` remains mandatory around `docker image load`. Optional post-load blob extraction stages new `upload_blob` segments (`0o600`) into `blobs/staging/` only after `docker image load` exits `0` (tolerating non-security `OSError` such as `ENOSPC` without failing the completed load), and promotes verified blobs into `blobs/sha256/` only after remote receipt publication succeeds.

## Decisions & Rejected Alternatives

- **Chosen (Option 1 — sparse upload + remote content-addressed blob cache):**
  - Controller scans the local v2 tar via `tarfile.open`, identifying cacheable `blobs/sha256/<hex>` spans (`>= 64 KiB` by default) using exact `member.offset_data` and `member.size` (preserving arbitrary PAX headers, directory headers, metadata files, padding, and EOF zero blocks verbatim inside `literal` segments).
  - Read-only `PROBE_BLOBS_PROGRAM` reports which verified blobs exist under `$SANDBOX_HOME/runtime/host-local-images/blobs/sha256/`.
  - Controller builds a `schema: 2` chunk manifest (`assembly.segments`: `literal`, `cached`, `upload_blob`) and streams the non-contiguous `source_ranges` over the existing parallel v2 chunk pipeline (`UploadConnections`, `SCM_RIGHTS` fence handoff, `.chunk` staging, resumable prefixes).
  - Remote coordinator verifies chunks + `sparse_sha256`, verifies cached blobs + full `bundle_digest` across `assembly.segments`, streams the reconstructed tar into `docker image load` under quarantine, atomically extracts new `upload_blob` spans (`0o600`) into `$SANDBOX_HOME/runtime/host-local-images/blobs/staging/` after `docker_exit == 0`, and releases chunks/reservation.
  - After `publish` succeeds, `COMMIT_BLOBS_PROGRAM` verifies and promotes staged blobs atomically into `blobs/sha256/` (`os.replace`), pins the receipt's blobs under `$SANDBOX_HOME/runtime/host-local-images/blobs/targets/<target_hash>.json` (last `2` receipts per `(project, environment)`), and enforces `14`-day TTL and `4 GiB` cap via `cleanup_blob_cache` (never writing into `blobs/sha256/` before publication).
- **Rejected (Option 2 — tunnelled registry or `skopeo`):** Adds a long-running service and listening port, requires an external registry image, duplicates blob storage outside Docker, bypasses resumable chunk uploads and storage-floor reservations, and alters Docker/OCI image identities on pull; `skopeo` is not installed on controller or remote hosts.

## Invariants / Traps

- Always slice `literal` spans up to `member.offset_data` and after `member.offset_data + member.size` rather than assuming fixed 512-byte headers so PAX extended headers and `> 8 GiB` members reconstruct byte-for-byte.
- Do not change the `schema: 1` `chunk-session` handshake behavior (`local_images_chunk_protocol_unsupported`); only `schema: 2` delta sessions negotiate `delta_protocol_unsupported`.
- When retrying after a pre-load `cached_blob_mismatch` or `reassembly_hash_mismatch`, confirm `effects.load == "not_started"` and either `effects.reservation == "released"` or `_reconcile_reservations` before re-admitting a fresh `reservation_id`.
- `cleanup_blob_cache` runs both after receipt publication and inside `_RECONCILE_PROGRAM` under `load-fence.lock` so idle/expired blobs are reclaimed before storage admission.
- `engine.lock` (`target_image_lease`) serializes pushes host-wide, so `cleanup_blob_cache` sweeping `blobs/staging/` only reclaims orphaned staging data from an aborted/unpublished load or refused commit rather than racing another live push.
- Newly committed `pin_digests` are retained for the active published receipt even if a single bundle temporarily exceeds the `4 GiB` cap until superseded and unpinned by subsequent pushes/reconciles; the blob cache sits outside the 3x active-transfer storage-floor reservation and is bounded ahead of admission.
- Fail-closed tamper recovery: if `unsafe_blob_cache` triggers during post-load staging in `chunk_upload`, `load-unverified` quarantine is intentionally preserved (`load=completed`, `quarantine=true`) for manual inspection and cleanup of `$SANDBOX_HOME/runtime/host-local-images/blobs/`; if it triggers during post-publish commit in `commit_blob_cache_target`, the receipt was already published (`load=completed`, `reservation=released`) and the refusal requires fixing the tampered `blobs/` tree.

## Pointers

- Controller delta planner & remote cache helpers: `sandbox/hosting/blob_delta.py`
- Remote chunk coordinator (`schema: 2`): `sandbox/hosting/chunk_upload.py`
- Non-contiguous range streaming: `sandbox/hosting/local_images.py:stream_archive`
- Chunk & receipt transport: `sandbox/transports/chunk_local_images.py`, `sandbox/transports/remote_local_images.py`
- Failure codes & phases: `sandbox/transports/chunk_failures.py`
- Protocol & shapes: `sandbox/remote_runtime/protocol.py`, `sandbox/remote_runtime/shapes.py`
- Docs: `docs/remote-hosting.md`
- Related: decision `0006`

## Decision Log

- 2026-12-09: Proposed. Implemented protocol `34` v2 layer-delta transfer and remote content-addressed blob cache per `sb feedback idea af9106e8`; independently reviewed (Neon Ultra and Claude Opus 5.5) with M1/L5 hardening and L1–L4 invariants documented before merge.
