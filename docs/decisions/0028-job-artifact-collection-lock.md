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

Covers the lock held while a job's declared files are copied, who may copy,
and which result a job gets when its supervisor and a reconciler both act.
A reconciler here is a status read or a startup reconcile that is about to
end a job as `interrupted`. It does so in these cases:

- the supervisor is lost, or its uncertain stop is settled;
- a startup reconcile finds the supervisor alive, but the recorded child PID
  now belongs to another process (`child_process_identity_mismatch`). The
  child was reaped, so the live supervisor may be about to write the real
  result.

It does not change artifact rows, the size limits, cleanup or the control
protocol. Managed-native jobs do not collect declared files. A reconcile that
ends an active job with no recorded supervisor identity does not collect and
does not check the lock.

## Hard Constraints

- A declared file is copied from the workspace. Once the job ends, its leases
  are released and its workspace can be cleaned up or reused, so no copy may
  run after that.
- Several processes can reconcile the same job at the same time, and a live
  supervisor can finish it at the same time.
- A command that exited 0 fails its job only for a reason its own supervisor
  finds, such as a declared file that does not exist. That another process
  collected the files is not a reason.
- A collector that crashes must not hold the job forever.
- The control protocol version and the payload keys stay as they are.

## Decisions & Rejected Alternatives

- **Chosen:** `collect()` takes an exclusive `flock` on the job directory
  itself (`jobs/<job_id>`) and holds it until every declared path has been
  tried. Under the lock it creates `artifacts/` if it is absent, then checks
  that the job has not ended, then copies.

  | Lock | `artifacts/` | Meaning |
  |---|---|---|
  | held | either | A collector is copying, or a reconciler is ending the job. |
  | free | exists | A collection began earlier. It may have finished or crashed. |

- **Chosen:** the row is the completion mark of each file. An `available` row
  is written after the file's bytes, so it means that the file is kept. No
  mark for the whole collection is needed.
- **Chosen:** the supervisor waits for the lock, without a time limit. Then it
  keeps every file that has an `available` row and collects only the other
  declared paths: those that a crashed collector did not reach, and those that
  an earlier collector could not keep. A new row replaces the old one. With
  every file kept already, it copies nothing and writes its own result. A
  declared file that still cannot be kept fails a job that exited 0, as it
  does without a second collector.
- **Chosen:** a reconciler does not wait, and never repeats a collection that
  began. `ending()` collects, then takes the lock again and holds it while the
  job is moved to `interrupted`. If the lock is held at either point,
  `ending()` yields False and the reconciler leaves the job, its leases and
  its workspace as they are. A later reconcile looks again.
- **Chosen:** the first terminal result stands, as before artifacts of failed
  jobs were kept. If the reconciler writes `interrupted` first, the
  supervisor's later result is refused, also for a command that exited 0. If
  the supervisor writes first, the reconciler changes nothing. New is only
  that a reconciler gives way while the supervisor holds the lock.
- **Chosen:** no timeout for a stale claim. The kernel drops the lock when the
  holder's process dies, so a free lock already shows that no collector is
  running. If no supervisor is left to finish a crashed collection, the files
  without a row are listed as `not_collected`.
- **Rejected:** a reconciler that does not collect when the supervisor is
  alive. It still ends the job as `interrupted` and gives up the workspace, so
  the files would be lost. It also would not help a supervisor that was judged
  lost by mistake.
- **Rejected:** failing the supervisor's collection because `artifacts/`
  exists. A job that exited 0 with every file kept ended as `failed` with
  `supervisor_error`.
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

- A reconciler that goes through `ending()` ends a job only when it holds
  the claim, or when the job directory does not exist. The startup branch for
  a job with no recorded supervisor identity is outside this record: it ends
  the job without collecting and without the claim. Any other error while taking the claim (no file
  descriptors left, for example) leaves the job as it is: another collector
  may hold the claim.
- An `available` row is trusted on resume only while its file is there with
  the recorded size. An interrupt right after the row is committed can remove
  the file; that path is then collected again.
- Lock order: job directory, then registry. No caller enters `collect()` or
  `ending()` with a registry write transaction open. Each artifact row is its
  own short write, so no transaction stays open during a copy.
- The output writer lock (0027) is on `output/`, a different directory. Its
  order is `output/`, then registry. No code holds both directory locks: the
  supervisor's output call has returned before it collects. Keep it that way.
- Any new code that ends a job as `interrupted` while its supervisor may still
  have files to copy must do it inside `with ending(...)`, and only when that
  yields True. Moving the transition out of the block looks harmless, but a
  supervisor could then start to copy just before the workspace is given up.
- `ending()` yields True when the files cannot be located or the copy fails,
  because that must not keep the job active. A held lock yields False, and so does a claim
  that could not be checked.
- The check that the job has not ended comes after `mkdir`. It looks safe to
  move it before, but then another collector could finish, the job could end
  and cleanup could remove `artifacts/` between the check and the `mkdir`, and
  the late collector would copy from a workspace the job no longer owns.
- Known limit: a collector that is alive but stalled, for example on a hung
  disk, keeps the job active and its leases held until that process ends.
- Known limit: the supervisor does not compare a file that is already kept
  with the workspace. If a supervisor is judged lost by mistake while its
  command still runs, a file kept then can be older than the final one.

## Pointers

- Code: `sandbox/jobs/artifacts.py:_claim`, `collect`, `keep_after_failure`,
  `keep_after_loss`
- Reconcilers: `sandbox/application/job_service.py:get`, `reconcile_startup`;
  `sandbox/jobs/stop_recovery.py:settle_uncertain_stop`
- Supervisor: `sandbox/jobs/supervisor.py:run_descriptor`, `_finalize_failure`
- Tests, in `tests/test_failed_job_artifacts.py`:
  - `test_concurrent_reconcilers_hold_workspace_during_artifact_copy`
  - `test_a_supervisor_waits_for_a_collector_before_it_ends_the_job`
  - `test_exit_zero_job_stays_succeeded_when_another_collector_finished`
  - `test_a_reconciler_that_ends_the_job_first_keeps_its_result_and_the_files`
  - `test_a_supervisor_finishes_a_collection_that_died_halfway`
  - `test_a_supervisor_collects_a_file_that_an_early_collector_did_not_find`
  - `test_a_collector_that_died_does_not_hold_the_job`
  - `test_a_late_collector_adds_nothing_once_the_job_ended`
  - `test_a_collection_the_lost_supervisor_began_is_not_repeated`
- Related: `docs/decisions/0027-job-output-writer-lock.md`

## Decision Log

- 2026-12-29: Proposed. A review found that a second reconciler could end a
  job while its files were still being copied.
- 2026-12-29: The supervisor finishes another collector's work instead of
  failing on it, and a reconciler holds the lock while it ends the job. A
  review found that a job that exited 0 with every file kept could end as
  `failed` with `supervisor_error`.
