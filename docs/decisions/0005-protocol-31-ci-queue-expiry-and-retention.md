---
id: 0005
title: Protocol 31 expires stale queued CI work and keeps CI job logs three days
status: accepted
updated: 2026-12-17
paths:
  - sandbox/remote_runtime/protocol.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/application/job_service.py
  - sandbox/application/context.py
  - sandbox/jobs/models.py
  - sandbox/jobs/registry.py
  - sandbox/jobs/supervisor.py
  - sandbox/commands/ci.py
  - tests/test_job_reconciliation.py
  - tests/test_job_supervisor.py
  - tests/test_job_queue_fifo.py
  - tests/test_remote_runtime_protocol_shapes.py
---

# 0005: Protocol 31 expires stale queued CI work and keeps CI job logs three days

## Scope & Non-Goals

CI jobs could wait in the queue, or hold a matrix parent open, long after
anyone wanted the result, and their logs aged out on the seven-day schedule
used for every job. Protocol 31 adds:

1. `CI_MAX_AGE_SECONDS` (6 hours) in `sandbox/jobs/models.py`. `sb ci` caps
   its timeout at this age, the supervisor ends a CI job that reaches it
   `timed_out`, and `JobService._queue_expired` treats a queued
   `ci` or `matrix` job older than it as expired.
2. `JobService._expire_queued_job`: an expired queued job moves to
   `interrupted` with `termination_reason: queue_expired`, only from the
   lifecycle it was read in, and a `ci` job only if it never launched.
   A status read of such a job expires it immediately.
3. Stale matrix parents: `reconcile_startup` reconciles an expired `matrix`
   parent through `_get_parent(stale_matrix=True)` once every member is
   terminal; a parent with no members ends `interrupted`
   (`matrix_expired`). It reads them from
   `JobRepository.list_expired_matrices`, oldest first and without parents
   that still own an active child, so newer active rows cannot keep them off
   the page. `JobRepository.accept` then refuses new members of a
   parent ended that way, except retries.
4. `CI_RETENTION_DAYS` (3): `retention_sweep` uses the shorter of this and the
   requested age for CI rows. The admission tick now runs the same bounded
   sweep as slot release.

Non-goals: no change to the queue order, the drain, or the retention rules for
non-CI jobs.

## Hard Constraints

- `CONTROL_PROTOCOL_OLDEST_SERVED` stays 1. The new keys are registry reads
  and transition fields inside the runtime; no controller payload is removed.
- A transition guarded by `expected_lifecycles` or `require_unlaunched` that
  loses a race raises `JobTransitionConflict` and leaves the row unchanged.

## Decisions & Rejected Alternatives

- **Chosen:** bump `CONTROL_PROTOCOL_SPOKEN` from 30 to 31 and record the new
  `JobService` / `JobRepository` keys in `control_shapes.json`, because
  `sandbox/application/job_service.py` and `sandbox/jobs/registry.py` are in
  `SHAPE_SOURCES` and protocol 30 is already in use. `30 -> 31` is one bump
  shared with resumable local image upload (decision 0006); both first appear
  together at `5f3c9a2df`, and no runtime speaks 31 with only one of them.
- **Rejected:** ending CI jobs on their requested deadline plus the queue grace
  only, because a long requested deadline kept stale CI work queued for days.

## Invariants / Traps

- Expiry never ends a running or launched job; that stays with the owner
  identity checks in `reconcile_startup`.
- A matrix parent is never made terminal while a member is still active.
  Every terminal parent transition, from startup expiry or a status read,
  passes `quiescent_matrix_members` so `JobRepository.transition` rechecks the
  membership and every descendant in its own transaction.
- Tests: `tests/test_job_reconciliation.py`, `tests/test_job_supervisor.py`,
  `tests/test_job_queue_fifo.py`, `tests/test_remote_runtime_protocol_shapes.py`.

## Pointers

- Code: `sandbox/application/job_service.py:_expire_queued_job`,
  `sandbox/application/job_service.py:_queue_expired`,
  `sandbox/application/job_service.py:retention_sweep`,
  `sandbox/application/context.py:run_admission_tick`
- Related: decision 0004 (`docs/decisions/0004-protocol-30-materialization-busy-holder.md`)

## Decision Log

- 2026-12-07: Proposed. Merged from `fix/ci-job-retention` (`baa6b48e4`), which
  spoke 29 on its own base; renumbered to 31 above protocol 30.
- 2026-12-07: Accepted. A status read now settles a parent only under the
  membership guard, and expired matrices get their own oldest-first page;
  shared 31 bump with 0006 recorded.
- 2026-12-17: Search for old output to prune in a read transaction. Recheck
  each candidate before deleting its output events under the writer lock.
