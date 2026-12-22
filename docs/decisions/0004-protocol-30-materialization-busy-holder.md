---
id: 0004
title: Protocol 30 reports the lock holder operation_id on remote source materialization busy refusals
status: accepted
updated: 2026-12-07
paths:
  - sandbox/remote_runtime/protocol.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/core/remote_materialization.py
  - sandbox/core/_remote.py
  - sandbox/cli.py
  - tests/test_materialization_busy_operation_id.py
  - tests/test_remote_runtime_protocol_shapes.py
---

# 0004: Protocol 30 reports the lock holder operation_id on remote source materialization busy refusals

## Scope & Non-Goals

When two concurrent controllers submit source syncs for the same remote checkout,
the second receives exit code 73 from the inline materialization coordinator
(`sandbox/core/remote_materialization.py`). Under protocol 29, the coordinator
exited 73 without naming the lock holder's `operation_id`, so callers saw the
literal placeholder `--operation-id OPERATION_ID` and no `operation_id` in CLI
JSON output (feedback `1838aa2d`).

Protocol 30 adds a bounded, validated JSON busy receipt on exit 73:

1. `COORDINATOR` reads the existing lock's `<lock>/control` file without taking
   a lock (`O_NOFOLLOW | O_NONBLOCK`, regular file, <= 4096 bytes), validates
   `operation_id` against `^[0-9a-f]{32}$`, and prints
   `{"holder_operation_id": <id|null>, "schema_version": 1, "state": "busy"}`
   before exiting 73.
2. `RemoteMaterializationLease._call` parses and re-validates
   `holder_operation_id` onto `RemoteMaterializationBusy.operation_id`.
3. `_remote_materialization_lock` prefers a locally recorded `pending` operation
   id and falls back to `busy.operation_id`, substituting the real id into the
   inspect command and propagating it to `cli._transient_remote_error`
   (`detail: {"operation_id": ...}`, `retryable: false`).

Non-goals: no change to lock acquisition semantics, no automatic stealing or
releasing of another controller's lock, and no change to `retryable: false`.

## Hard Constraints

- `CONTROL_PROTOCOL_OLDEST_SERVED` stays 1. Existing v28 and v29 controllers
  continue to work against a migrated v30 runtime, and the controller sends
  `COORDINATOR` inline on every SSH call so producer and parser come from the
  same revision.
- Never leak file paths, raw file contents, or arbitrary strings from
  `<lock>/control`: only a 32-character lowercase hex `operation_id` crosses
  the wire; any missing, symlinked, oversized, corrupt, or non-hex value
  degrades cleanly to `None`.
- Reading `<lock>/control` on busy must never acquire, block on, or mutate the
  lock.

## Decisions & Rejected Alternatives

- **Chosen:** bump `CONTROL_PROTOCOL_SPOKEN` from 29 to 30 and record the new
  `COORDINATOR` / `_busy_holder` keys in `control_shapes.json`, because
  `sandbox/core/remote_materialization.py` is in `SHAPE_SOURCES` and protocol
  29 is already published on `origin/latest`.
- **Rejected:** obfuscating the dict keys to evade `shapes.py`, because the
  shape guard exists to keep wire changes explicit and auditable.
- **Rejected:** keeping the literal `OPERATION_ID` placeholder, because agents
  cannot inspect a lock holder without its operation id.

## Invariants / Traps

- Both `COORDINATOR` and `_busy_holder` / `RemoteMaterializationBusy.__init__`
  independently validate `^[0-9a-f]{32}$`. Do not trust unvalidated strings.
- `O_NOFOLLOW | O_NONBLOCK` + regular-file check prevents blocking on FIFOs or
  following symlinks inside the lock directory.
- `detail` is omitted from CLI JSON when `operation_id` is `None`.
- Tests: `tests/test_materialization_busy_operation_id.py`,
  `tests/test_remote_runtime_protocol_shapes.py`.

## Pointers

- Code: `sandbox/core/remote_materialization.py:COORDINATOR`,
  `sandbox/core/remote_materialization.py:_busy_holder`,
  `sandbox/core/_remote.py:_remote_materialization_lock`,
  `sandbox/cli.py:_transient_remote_error`
- Related: decision 0003 (`docs/decisions/0003-protocol-29-refusal-reasons.md`)

## Decision Log

- 2026-12-07: Proposed. Bump to protocol 30 so `RemoteMaterializationBusy`
  carries the validated 32-hex lock holder `operation_id`.
- 2026-12-07: Accepted after independent read-only review.
- 2026-12-22: `retryable` is now true when the holder is live: it runs a step (its flock
  is in `/proc/locks`), wrote to the lock in the last 30 s, or released it since. The refusal then also says
  to start again in about 15 seconds. One more read-only command finds this out, so the
  busy receipt and the protocol stay the same. An operation this controller lost, or a
  look that fails, stays `retryable: false`. For its first 30 s, a lock that another
  controller just lost also looks live; the next start then gets the plain refusal.
