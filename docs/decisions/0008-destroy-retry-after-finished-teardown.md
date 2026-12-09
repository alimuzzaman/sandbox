---
id: 0008
title: A destroy may retry over the fence of an earlier destroy whose teardown script exited
status: proposed
updated: 2026-12-09
paths:
  - sandbox/hosting/destroy.py
  - tests/test_hosting_destroy.py
---

# 0008: A destroy may retry over the fence of an earlier destroy whose teardown script exited

## Scope & Non-Goals

`host destroy` (and `host stack down`, which calls it) writes a durable
`active_operation` fence of action `destroy` on the target and its namesakes
before its first remote step. Until now, any failure kept that fence, and every
later destroy refused with `target_fenced` unless `--clear-fenced` was passed.
`host stack down` has no `--clear-fenced`, so a stack whose teardown failed once
could never be removed through the normal path (pr-hub-710 on xspeed-dev,
2026-12-09: one `remote_teardown_incomplete`, then `target_fenced` every three
minutes).

This record covers only the destroy-after-destroy case. Apply, recovery,
image activation, `retire-delivery` and host exec keep refusing any destroy
fence. It does not change what `--clear-fenced` does.

## Hard Constraints

- The fence exists because an interrupted run's remote shell may still be
  working. A retry must never start while that can be true.
- `ssh_run` raises `TimeoutExpired` on a local timeout, and exit 255 is SSH's
  own failure: in both cases the remote command may still run.
- State writes follow decision 0001: `state.lock` only, a fresh read, change only
  the records this run owns.

## Decisions & Rejected Alternatives

- **Chosen:** when the Compose teardown script returns its own non-zero exit
  (any code but 255), destroy records `finished_at` and `code` on the fence it
  wrote, if the fence is still exactly its own. A later destroy does not count
  such a fence as blocking. The retry writes a fresh fence before its own remote
  step.
- **Rejected:** clearing the fence on failure, because apply and recovery would
  then run against a half-removed stack.
- **Rejected:** ignoring destroy fences older than some age, because no age
  proves a remote shell has ended.
- **Rejected:** adding `--clear-fenced` to `stack down`, because automated
  callers (Miu) would pass it without the human check it stands for.
- Route, certificate and native teardown failures keep the old behaviour; they
  may be extended later with the same evidence rule.

## Invariants / Traps

- Only a `DestroyError` with `remote_returned` set marks the fence. Never mark it
  on `TimeoutExpired`, `OSError`, exit 255, or a failure before the remote step.
- `_mark_destroy_finished` changes a fence only when it equals this run's
  fence, so it never touches a newer run's fence.
- Every reader other than destroy keeps treating any `active_operation` as
  blocking. Do not teach them about `finished_at`.
- Tests: `tests/test_hosting_destroy.py`
  (`test_a_failed_teardown_reports_stderr_and_lets_a_destroy_retry`,
  `test_an_ssh_failure_keeps_the_fence_blocking`,
  `test_an_unfinished_destroy_fence_still_refuses`,
  `test_fence_write_reloads_state_under_the_lock`).

## Pointers

- Code: `sandbox/hosting/destroy.py:execute`, `_teardown`, `_finished_destroy`,
  `_mark_destroy_finished`
- Related: `docs/decisions/0001-hosting-state-lock-reservation.md`,
  `docs/remote-hosting.md` (host destroy)

## Decision Log

- 2026-12-09: Proposed, with a retry in the teardown's source cleanup when a
  container disappears between `docker ps` and `docker inspect` (the exit 3
  behind pr-hub-710).
