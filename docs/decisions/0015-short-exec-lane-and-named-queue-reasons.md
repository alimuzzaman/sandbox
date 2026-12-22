---
id: 0015
title: A reserved short lane for short exec jobs, and queue reasons that name the cause
status: accepted
updated: 2026-12-22
paths:
  - sandbox/jobs/scheduler.py
  - sandbox/config/job_scheduler.py
  - sandbox/application/job_service.py
  - tests/test_short_lane.py
---

# 0015: A reserved short lane for short exec jobs, and queue reasons that name the cause

## Scope & Non-Goals

On xspeed-dev (2026-12-10) the store-notice re-lay ran three steps of about
two seconds each (`names`, `info`, `preflight`), each an `sb job-start
--remote` exec job in workspace `xs-add-site`. They waited 2.5, 9 and 2.5
minutes for a slot. The job list shows why: `max_parallel` is 4 there, and
from 07:01 to 07:20 the follow supervisor kept every slot busy with
`host follow apply` jobs (deadline 6600 s, five to seven minutes each), plus
their nested children on borrowed slots. Every job that started ahead of the
steps was accepted before them, so the queue order was FIFO. No other
`xs-add-site` job overlapped them, so the workspace lock played no part. Every
refusal was stored as `workspace_or_capacity_busy`, which hid all of this.

This decision covers:

1. A reserved short lane, beside the fast lane of decision 0002, for short
   top-level `exec` jobs.
2. The drain offering reserved-lane slots while every normal slot is held.
3. A queue reason that says which check refused.

It does not change `max_parallel`, the floors, the workspace or instance
rules, nested-slot borrowing, or any wire shape.

## Hard Constraints

- `jobs.scheduler` is a v28 wire and config shape; it cannot gain a key
  (decision 0002). The lane size is an environment variable, like the fast
  lane's.
- No controller-to-runtime payload or receipt changes, so there is no protocol
  bump and no per-verb minimum moves (decision 0014). `python -m
  sandbox.remote_runtime.shapes` reports no diff.
- Rows queued by an older runtime keep `workspace_or_capacity_busy` on disk;
  admission must still treat them as waiting for a slot.
- Old controllers display `queue_reason` but never branch on its value.

## Decisions & Rejected Alternatives

- **Chosen: lane eligibility by the enforced deadline.** A top-level `exec`
  job with `target_kind` local, a deadline from 1 to 300 s and a cancel grace
  of at most 30 s may take one of `SANDBOX_JOB_SHORT_LANE_SLOTS` (default 2,
  at most 4) reserved slots, numbered from -101. The supervisor enforces both,
  so a lane slot is held for at most 330 s. That is the bound that matters for
  host capacity. (A grace can be up to 600 s, which is why it is part of the
  rule. The fast lane has no grace limit yet.)
- **Rejected: a declared read-only flag.** The server cannot check that a job
  only reads, so the flag would be a promise, not a bound. A "read-only" job
  with a long deadline could still hold a lane slot for hours. It would also
  add a submission key, which is a protocol bump that refuses every updated
  controller against an unmigrated runtime for `job.exec`. Writes in the lane
  stay safe because the workspace lock still serializes same-workspace jobs.
- **Rejected: guessing from argv** (`info`, `status`, `preflight`). Argv says
  nothing reliable about cost.
- **Rejected: sharing the fast-lane slots.** Their 120 s bound was sized for
  `server-exec`; 300 s exec jobs there would bring back the wait decision 0002
  removed.
- **Chosen: FIFO inside the lane.** A short job takes a lane slot only when
  no older waiting job is itself lane-eligible (`older_short_lane_candidate`).
  Against long jobs it goes first, as the fast lane does.
- **Chosen: the drain tries lane-eligible jobs when every normal slot is
  held and their lane has a free slot** (`lane_has_room`). Before, the drain
  skipped every non-borrowing job then, so a queued fast-lane job reached a
  freed reserved slot only on a status read. With the lane full they are
  still skipped without opening a transaction.
- **Chosen: capacity before order.** When every normal slot is held, every
  waiting job says `capacity_busy`, not only the oldest. `queue_order` means
  a slot is free but an older job goes first, or an older short job waits for
  a lane slot. Both refusals make the drain continue, so only the label
  changes.
- **Chosen: named queue reasons.** `capacity_busy`, `queue_order`,
  `workspace_busy`, `instance_busy` and `resource_floor` replace the shared
  `workspace_or_capacity_busy`. The older-candidate query accepts all of
  them and the legacy value. This supersedes spec 083 FR-014's "values are
  unchanged" for these refusals.

## Invariants / Traps

- Lane slots never lend to nested jobs: `borrows_parent_slot` requires a
  positive slot. Keep it so.
- Slot ranges must not overlap: normal > 0, fast -1..-99, short <= -100
  (`_LANE_SLOTS`). `adopt_uncovered` only adds positive slots.
- Do not widen `SHORT_LANE_KINDS` to `test`, `ci` or `server-cli` without a
  new bound: those can build images or start stacks within 300 s.
- `BUSY_QUEUE_REASONS` must keep `workspace_or_capacity_busy` while any
  runtime from before this decision can have queued rows.
- A rollback to a runtime from before this decision briefly weakens FIFO for
  rows queued with the new reasons: the old candidate query matches only the
  legacy value, so a newer submission can take a freed slot first. It heals
  itself, because the old drain still walks every queued job in order and
  rewrites the reason.
- A lane job's queue position counts the older long jobs it will pass, so it
  overstates the wait.
- Tests: `tests/test_short_lane.py`, plus the updated reasons in
  `tests/test_job_queue_fifo.py`, `tests/test_job_matrix.py` and
  `tests/test_job_service.py`.

## Pointers

- Code: `sandbox/jobs/scheduler.py` (`short_lane_eligible`,
  `older_short_lane_candidate`, `JobScheduler.acquire`, `_BUSY_REASONS`),
  `sandbox/config/job_scheduler.py:short_lane_slots_from_env`,
  `sandbox/application/job_service.py:drain_queue`.
- Docs: `docs/remote-job-runtime.md` (Admission order).
- Evidence: `/Users/alim/Sites/git/.scratch/sandbox/scheduler-read-lane-evidence/`.

## Decision Log

- 2026-12-10: Proposed.
- 2026-12-13: accepted. The owner accepted the decision and approved its
  rollout to xspeed-dev.
- 2026-12-22: `job-list` computes queue positions from the same candidates as
  `queue_details`. Admission order is unchanged.
