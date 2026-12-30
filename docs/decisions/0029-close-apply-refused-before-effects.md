---
id: 0029
title: A host apply that changed nothing closes its own delivery
status: proposed
updated: 2026-12-30
paths:
  - sandbox/delivery/hosting.py
  - sandbox/commands/hosting.py
  - tests/test_hosting_retirement.py
  - tests/test_delivery_repair.py
---

# 0029: A host apply that changed nothing closes its own delivery

## Scope & Non-Goals

Covers how `sb host apply` closes its delivery record when it fails after
admission and before its first recorded effect, when that write happens, and
what a repeated `sb host retire-delivery` answers.

It does not change admission, the predecessor check, the port and hostname
reservation (0001), image activation, `host recover` or the control protocol.
It adds no flag. A combined "retire and apply" flag would be a new job
argument, which needs a protocol change.

## Hard Constraints

- The next apply is admitted only when the target's recorded predecessor is
  final (`HostingAttempt.require_previous_snapshot`). An `unknown` record
  fences the target until an operator retires it.
- A failure after any effect, or after a possible one, must keep that fence.
- A final delivery record is never rewritten.
- Servers run older code, so nothing sent to a remote may change.

## Decisions & Rejected Alternatives

- **Chosen:** the record closes as `failed` with stage `admission` when all
  three of these hold. Otherwise it stays `unknown`, except for the build and
  publish-lock phases that already closed as `failed`.
  1. The attempt has recorded no checkpoint (`recorded_no_effect`).
  2. No effect outside the record was entered (`unrecorded_effect`).
  3. No reply of the server owner's own child was lost
     (`owner_effect_unknown`).

  Every step between the admission and the first checkpoint:

  | Step | Can the server have changed? | Closes as |
  |---|---|---|
  | Delivery reservation fails after the admission was committed | no | stays incomplete, as before |
  | Private target with a blue-green strategy is refused | no, local check | `failed` |
  | Old zone claims are marked pending | no, local state only | `failed` |
  | Shared zone claim is bound (`bind_pending`) | yes, on the zone store | `unknown` |
  | Cloudflare client and front-door selection | no, local | `failed` |
  | Front-door preflight | no, it only reads (`nginx -t`, `nginx -T`) | `failed` |
  | Wildcard preflight | no, it reads the zone, records and issuer configuration | `failed` |
  | Refusal of a proxied record for a private target | no, it reads records | `failed` |
  | Deny route for a private target | yes, a checkpoint comes first | `unknown` |
  | Read of the current route | no | `failed` |

  Source upload, the disk check with its rollback reserve, image build,
  containers, DNS writes and route changes all come after the
  `source_publish` checkpoint. The target lease is taken before admission and
  released by the apply; it is not a deployment effect. Decision 0032 covers the
  steps between that checkpoint and the first change to the deployed files.
- **Chosen:** the record is closed inside the target lock, before the next
  apply of that target can read it. The error envelope is printed later from
  the same result.
- **Chosen:** a second retire of the same request returns the stored summary
  with `already_retired: true` and exit 0. It never writes the delivery record.
  It reads the request in the scope of the current checkout. Only when that
  scope never had such a request does it read the attempt that the target's hosting
  record names, which is how a later checkout of a stack finds it. If neither
  has it, the answer is `required_evidence_missing`.
- **Chosen:** when retention has deleted the detail of the current scope's
  request and only its guard is left, every retire refuses with
  `delivery_request_expired`. It reads and changes no other checkout's
  attempt.
- **Chosen:** a second retire also checks host state. If the first one closed
  the delivery record but could not take the state lock, the second one takes
  the lock, clears the unproven revision claims and adds
  `host_state_cleanup: completed`. It does so only when the hosting record
  names this exact attempt: request id, scope and operation id.
- **Chosen:** while another fence for that request remains, or the lock stays
  busy, it exits 1 with `host_state_cleanup: pending` and `next_command`. A
  hosting record without a bound attempt counts as such a fence.
- **Rejected:** treating every failure without a checkpoint as `failed`. The
  shared zone claim is written before the first checkpoint.
- **Rejected:** moving the first checkpoint before the preflight. Each refusal
  would then look like an effect, which is the reported problem.
- **Rejected here, replaced by 0032:** closing low-disk refusals as `failed`.
  The disk check runs after the `source_publish` checkpoint, so the absence of a
  checkpoint cannot prove it.
- **Rejected:** a second retire that clears `active_operation`,
  `recovery_uncertainty` or an active image activation. A recovery or an
  activation may own the fence by then.
- **Rejected:** a search for a retired request in every scope. Another checkout
  can reuse the request id, and its retired attempt would hide the conflict of
  this one.

## Invariants / Traps

- A new step between `attempt.reserve` and the first `attempt.checkpoint` must
  only read. If it writes to a server, a DNS zone or a shared store, call
  `checkpoint` first or set `unrecorded_effect` in the delivery holder before
  the write.
- `checkpoint` changes the attempt in memory before it writes. A checkpoint
  whose write fails therefore counts as an effect. Keep that order.
- An interruption (`KeyboardInterrupt`, a killed job) and an exception outside
  `_HOST_APPLY_FAILURES` leave the record open, and it must be retired.
- Closing this record cannot hide an older uncertain one: an apply is admitted
  only after its predecessor is final.
- The reservation of port and names stays with the failed target, because its
  hosting operation changed at admission. The next apply of the target
  replaces it.
- `already_retired` depends on the fixed reason that retirement stores. An
  attempt that its owner closed still refuses `delivery_terminal_conflict`,
  also when another checkout retired an attempt with the same request id.
- Known limit, older than this decision: the first retire commits the delivery
  record before it takes the state lock, and then clears the fences without
  checking the request again. A new apply admitted in that gap can lose its
  staged revision or activation fence. The second retire does not widen the
  gap, because it checks the exact attempt again under the lock.

## Pointers

- Code: `sandbox/commands/hosting.py:_refused_before_effects`,
  `_close_failed_delivery`, `retire_delivery`, `_finish_retired_cleanup`;
  `sandbox/delivery/hosting.py:HostingAttempt.recorded_no_effect`,
  `retire_interrupted_operation`, `names_operation`
- Tests: `tests/test_hosting_retirement.py` (`PreEffectFailure`,
  `ClosingOrder`, and the second-retire tests in `RetirementOutcomes`),
  `tests/test_delivery_repair.py`
- Related: `docs/decisions/0001-hosting-state-lock-reservation.md`,
  `docs/decisions/0032-close-apply-failed-before-reset.md`,
  `docs/delivery-outcomes.md`

## Decision Log

- 2026-12-30: Proposed. A refusal in the front-door preflight left the target
  fenced although nothing had changed.
- 2026-12-30: After an external review, a second retire no longer reports
  success while the request still fences the target, and no longer reads
  another checkout's record by request id.
- 2026-12-30: After the second review, an expired request of the current
  checkout refuses instead of selecting the attempt of another one.
- 2026-12-30: 0032 extends this to the source stage: a low-disk refusal and a
  failed source upload now close as `failed` at stage `source`.
