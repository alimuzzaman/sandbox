---
id: 0006
title: Protocol 31 records the resumable, chunked v2 local image upload shapes
status: accepted
updated: 2026-12-07
paths:
  - sandbox/remote_runtime/protocol.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/remote_runtime/shapes.py
  - sandbox/hosting/local_images.py
  - sandbox/hosting/resumable_upload.py
  - sandbox/hosting/chunk_upload.py
  - sandbox/transports/remote_local_images.py
  - sandbox/transports/chunk_local_images.py
  - sandbox/transports/chunk_connections.py
  - sandbox/transports/chunk_failures.py
  - tests/test_remote_local_images.py
  - tests/test_chunk_connections.py
  - tests/test_remote_runtime_protocol_shapes.py
  - sandbox/cli.py
  - sandbox/commands/hosting.py
  - tests/test_cli.py
---

# 0006: Protocol 31 records the resumable, chunked v2 local image upload shapes

## Scope & Non-Goals

`origin/codex/resumable-local-image-upload` (5 commits, 2026-11-04) adds
resumable v2 image uploads: verified retained prefixes, a bounded parallel
chunk pool (`--upload-streams`, default 8), serially authenticated SSH masters,
fenced reclamation of idle chunk caches before storage admission, and
structured failure receipts. Its worker programs travel inline (`python3 -c`)
from the controller, so producer and parser come from the same revision.

That branch bumped `CONTROL_PROTOCOL_SPOKEN` 22 -> 25 on its own base. The
integration branch had already used 23-30 for unrelated payloads (decisions
0003, 0004). The merge keeps every 23-30 change and records the upload shapes
under 31.

30 -> 31 is one integrated bump with two halves: CI queue expiry and log
retention (decision 0005: `sandbox/application/job_service.py`,
`sandbox/jobs/registry.py`) and this upload change (six newly tracked sources
plus the already tracked `sandbox/transports/remote_local_images.py`). The CI
half reached the integration branch first, at `cd451c4bd`; both halves first
appear together at `5f3c9a2df`. A runtime between those two revisions declares
31 without the upload shapes.

Non-goals: no change to `CONTROL_PROTOCOL_OLDEST_SERVED`, storage floor policy
or the 3x admission estimate; no owner-target (`sb server` local) support for
the chunk path. The pre-existing `_prefix_load_archive` path already builds
`ssh_command_args(entry)` and is not owner-aware either.

## Hard Constraints

- `CONTROL_PROTOCOL_OLDEST_SERVED` stays 1.
- The branch's own numbers 23-25 were never migrated to a remote (its docs say
  "pending runtime migration"). A runtime installed from that branch alone
  would declare 25 while lacking the integration branch's 23-30 payloads; do
  not install from it. Install only from `5f3c9a2df` or a later revision.
- `control_shapes.json` is regenerated with
  `python -m sandbox.remote_runtime.shapes --write`, never hand-merged.

## Decisions & Rejected Alternatives

- **Chosen:** record the upload shapes under the same 30 -> 31 bump as
  decision 0005 and add the six upload sources to `SHAPE_SOURCES`, because
  they put new payload keys on the controller-to-remote wire.
- **Rejected:** keeping the branch's 25, because 25 already names a different
  shape set on the integration branch.
- **Rejected:** taking either side of the conflicted manifest, because each
  side omits the other's shapes.

## Invariants / Traps

- After regeneration, only the seven upload sources differ from protocol 30,
  and each matches the branch's recorded shape exactly.
- The v2 chunk path starts with an in-band `chunk-session` frame (schema 1)
  from the coordinator. A missing or different frame refuses with
  `local_images_chunk_protocol_unsupported`; there is no silent fallback.
  `local_images_resume_protocol_unsupported` belongs to the older contiguous
  prefix helper (`_prefix_load_archive`), not to the chunk path.
- The coordinator admits a receiver by waiting up to `min(timeout, 30)`
  seconds for a stream slot (`wait_for_slot`). The controller connects for the
  next chunk as soon as it reads `chunk-verified`, often before the previous
  receiver's EOF frees its slot; a non-blocking check refused that handoff even
  with `--upload-streams 1`. Only an expired wait is overload.
- A reclaimed plan's `manifest.json` is the only attribution of its project's
  reservation, so cleanup deletes chunk data, then releases the reservation,
  then deletes the manifest. A crash or failed release leaves a manifest-only
  plan that the next reconcile attributes and releases. Callers without a
  release step (the coordinator) leave that manifest for the reconcile.

## Pointers

- Code: `sandbox/transports/remote_local_images.py:load_archive`,
  `sandbox/transports/chunk_local_images.py:load_chunks`,
  `sandbox/hosting/chunk_upload.py`
- Docs: `docs/remote-hosting.md` "Resumable upload safety and failures"
- Related: decisions 0003, 0004

## Decision Log

- 2026-12-07: Proposed. Merge the resumable upload branch and renumber its
  protocol bump to 31. Needs independent read-only review before merge.
- 2026-12-07: Accepted after independent review. Fixed the review's two
  defects (receiver slot handoff refusal; manifest deleted before reservation
  release) without changing recorded shapes; corrected the id and handshake
  description.
