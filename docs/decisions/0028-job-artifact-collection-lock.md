---
id: 0028
title: A job keeps its workspace while its artifacts are copied
status: proposed
updated: 2026-12-29
paths:
  - sandbox/jobs/artifacts.py
  - sandbox/jobs/stop_recovery.py
  - sandbox/jobs/supervisor.py
  - sandbox/application/job_service.py
  - tests/test_failed_job_artifacts.py
---

# 0028: A job keeps its workspace while its artifacts are copied

## Scope & Non-Goals

Covers the lock held while a job's declared files are copied, and what the
supervisor and a reconciler do when another collector holds it. A reconciler
here is a status read or a startup reconcile that ends a job whose supervisor
is lost.

It does not change artifact rows, the size limits, cleanup or the control
protocol. Managed-native jobs do not collect declared files. A reconcile that
ends an active job with no recorded supervisor identity does not collect and
does not check the lock.

## Hard Constraints

- A declared file is copied from the workspace. Once the job ends, its leases
  are released and its workspace can be cleaned up or reused, so the copy must
  finish first.
- Several processes can reconcile the same job at the same time. Before this
  lock, a second one took the existing `artifacts/` directory as finished work
  and ended the job during the first one's copy.
- A collector that crashes must not hold the job forever.
- The control protocol version and the payload keys stay as they are.

## Decisions & Rejected Alternatives

- **Chosen:** `collect()` takes an exclusive `flock` on the job directory
  itself (`jobs/<job_id>`) and holds it until every declared path has been
  tried. Under the lock it creates `artifacts/`, then checks that the job has
  not ended, then copies. The lock and the directory give two states:

  | Lock | `artifacts/` | Meaning |
  |---|---|---|
  | held | either | A collector is running. |
  | free | exists | Collection began earlier. It is never repeated, even if that collector crashed. |

- **Chosen:** a reconciler does not wait. When the lock is held,
  `keep_after_loss` returns False and the reconciler leaves the job, its
  leases and its workspace as they are. The collector that holds the lock ends
  the job, or a later reconcile does.
- **Chosen:** a supervisor waits for the lock, without a time limit, before it
  ends the job. When it gets the lock after another collector finished, it
  copies nothing. For a job that did not succeed, it then records the job's
  own result. A job that exited 0 fails with `supervisor_error`, because its
  supervisor could not collect; if a reconciler ended the job first, that
  outcome stands.
- **Chosen:** no timeout for a stale claim. The kernel drops the lock when the
  holder's process dies, so a free lock already shows that no collector is
  running. Files a crashed collector did not record are listed as
  `not_collected`.
- **Rejected:** the existence of `artifacts/` as the only claim. It cannot
  tell a running copy from a finished one.
- **Rejected:** a claim with a time limit or a heartbeat. A slow copy could
  outlive the limit, and the workspace would be released during the copy.
- **Rejected:** a claim column in the registry. It would need its own rule for
  a crashed owner.
- **Rejected:** a separate lock file, for the reasons in 0027.
- **Rejected:** a reconciler that waits. A status read would block for the
  length of a copy.

## Invariants / Traps

- Lock order: job directory, then registry. The caller enters `collect()` with
  no registry write transaction open. Each artifact row is its own short
  write, so no transaction stays open during a copy.
- The output writer lock (0027) is on `output/`, a different directory. Its
  order is `output/`, then registry. No code holds both directory locks: the
  supervisor's output call has returned before it collects. Keep it that way.
- Any new code that ends a job whose supervisor is lost must call
  `keep_after_loss` first and must not end the job when it returns False.
  `settle_uncertain_stop` gets the same answer through `before_end`.
- `keep_after_loss` returns True when the files cannot be located or the copy
  fails, because that must not keep the job active. Only a held lock returns
  False.
- The check that the job has not ended comes after `mkdir`. It looks safe to
  move it before, but then another collector could finish, the job could end
  and cleanup could remove `artifacts/` between the check and the `mkdir`, and
  the late collector would copy from a workspace the job no longer owns.
- Known limit: a collector that is alive but stalled, for example on a hung
  disk, keeps the job active and its leases held until that process ends.

## Pointers

- Code: `sandbox/jobs/artifacts.py:_claim`, `collect`, `keep_after_failure`,
  `keep_after_loss`
- Reconcilers: `sandbox/application/job_service.py:get`, `reconcile_startup`;
  `sandbox/jobs/stop_recovery.py:settle_uncertain_stop`
- Supervisor: `sandbox/jobs/supervisor.py:run_descriptor`, `_finalize_failure`
- Tests, in `tests/test_failed_job_artifacts.py`:
  - `test_concurrent_reconcilers_hold_workspace_during_artifact_copy`
  - `test_a_supervisor_waits_for_a_collector_before_it_ends_the_job`
  - `test_a_collector_that_died_does_not_hold_the_job`
  - `test_a_late_collector_adds_nothing_once_the_job_ended`
  - `test_a_collection_the_lost_supervisor_began_is_not_repeated`
- Related: `docs/decisions/0027-job-output-writer-lock.md`

## Decision Log

- 2026-12-29: Proposed. A review found that a second reconciler could end a
  job while its files were still being copied.
