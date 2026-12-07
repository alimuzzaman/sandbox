---
id: 0005
title: Protocol 31 records the resumable, chunked v2 local image upload shapes
status: proposed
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
---

# 0005: Protocol 31 records the resumable, chunked v2 local image upload shapes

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
as one new number, 31.

Non-goals: no change to `CONTROL_PROTOCOL_OLDEST_SERVED`, storage floor policy
or the 3x admission estimate; no owner-target (`sb server` local) support for
the chunk path. The pre-existing `_prefix_load_archive` path already builds
`ssh_command_args(entry)` and is not owner-aware either.

## Hard Constraints

- `CONTROL_PROTOCOL_OLDEST_SERVED` stays 1.
- The branch's own numbers 23-25 were never migrated to a remote (its docs say
  "pending runtime migration"). A runtime installed from that branch alone
  would declare 25 while lacking the integration branch's 23-30 payloads; do
  not install from it. Install only from a revision that speaks 31.
- `control_shapes.json` is regenerated with
  `python -m sandbox.remote_runtime.shapes --write`, never hand-merged.

## Decisions & Rejected Alternatives

- **Chosen:** bump 30 -> 31 and add the six upload sources to `SHAPE_SOURCES`,
  because they put new payload keys on the controller-to-remote wire.
- **Rejected:** keeping the branch's 25, because 25 already names a different
  shape set on the integration branch.
- **Rejected:** taking either side of the conflicted manifest, because each
  side omits the other's shapes.

## Invariants / Traps

- After regeneration, only the seven upload sources differ from protocol 30,
  and each matches the branch's recorded shape exactly.
- V2 resume refuses without an in-band upload protocol 2 offer
  (`local_images_resume_protocol_unsupported`); there is no silent fallback.

## Pointers

- Code: `sandbox/transports/remote_local_images.py:load_archive`,
  `sandbox/transports/chunk_local_images.py:load_chunks`,
  `sandbox/hosting/chunk_upload.py`
- Docs: `docs/remote-hosting.md` "Resumable upload safety and failures"
- Related: decisions 0003, 0004

## Decision Log

- 2026-12-07: Proposed. Merge the resumable upload branch and renumber its
  protocol bump to 31. Needs independent read-only review before merge.
