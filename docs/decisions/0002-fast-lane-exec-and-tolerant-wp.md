---
id: 0002
title: Reserved server-exec fast-lane slots and a tolerant remote-WP revision reader
status: proposed
updated: 2026-12-06
paths:
  - sandbox/jobs/scheduler.py
  - sandbox/application/server_cli_exec.py
  - sandbox/commands/wp.py
  - sandbox/core/_remote.py
  - mcp/wp-server/server.py
---

# 0002: Reserved server-exec fast-lane slots and a tolerant remote-WP revision reader

## Scope & Non-Goals

Two changes from Phase 4 of
`docs/plans/2026-12-06-sandbox-turn-efficiency-master-plan.md`. Both remove
waits that cost an agent several turns without adding any authority.

1. **Fast lane (Task 4.1).** A short original `server-exec` job (`sb host
   exec` on a joined remote, and `sb wp --remote R --stack S`, which hands off
   to it) can take one of a few reserved host slots beyond `max_parallel`.
   It no longer waits behind long batch jobs that hold every normal slot.
2. **Tolerant remote-WP reader (Task 4.2).** The remote WordPress control
   path accepts an exact runtime revision match or a compatible
   `CONTROL_PROTOCOL_SPOKEN` verdict. `--strict-runtime` keeps exact equality.

Non-goals:

- No new authority. The fast lane changes the queue order only.
- No protocol bump. `CONTROL_PROTOCOL_SPOKEN` stays at 28, and no payload or
  receipt shape changes.
- No change to the exact-revision checks that bind a plan to its apply:
  `sandbox/resources/host_memory/remote.py` and
  `sandbox/resources/cleanup_routine/host.py` stay strict.
- No fast lane for nested jobs, batch jobs, or any job kind other than the
  original server exec.

## Hard Constraints

- A runtime from before this decision refuses unknown `jobs.scheduler` keys,
  in its own config and in a policy payload that a remote returns
  (`normalize_job_scheduler`). A default policy must keep the old three-key
  shape on every wire and in every config write.
- `host_capacity_leases.slot` is the `INTEGER PRIMARY KEY`. Every existing
  reader counts one row per held slot. A rolled-back runtime must still read a
  table that holds fast-lane rows, and must still count those rows.
- Admission runs on the host that owns the job registry. The facts that make a
  job eligible must come from the accepted job row, not from caller metadata.
- Nested jobs borrow a waiting parent's slot (`slot_handover.may_borrow`).
  This is how a parent that holds every slot avoids a deadlock.
- Remote-WP compatibility is decided by `sandbox/remote_runtime/verdict.py`
  (`CONTROL_PROTOCOL_SPOKEN`, `_OLDEST_SERVED`). `--strict-runtime` /
  `SANDBOX_STRICT_RUNTIME=1` demands the exact revision (gotcha 28).

## Decisions & Rejected Alternatives

### Fast lane

- **Chosen:** `jobs.scheduler.fast_lane_slots` (default `2`, range `0..4`)
  reserved slots. They are stored as negative slot numbers `-1..-N` in
  `host_capacity_leases`. A job is eligible only when its stored row is
  `kind='server-cli'`, `workspace_label='server-exec'`, `target_kind='local'`,
  has no parent, has `deadline_seconds` from 1 to 120, and has the
  `server_cli.exec_service` provenance that `receive_server_cli_exec`
  records (`fast_lane_eligible`). The supervisor enforces `deadline_seconds`,
  so a fast-lane job holds its slot for at most 120 seconds plus the kill
  grace.
- **Chosen:** an eligible job runs all the normal admission checks first: the
  policy, the already-admitted check, the memory and disk floors
  (`_resource_floor_available`), the workspace check, and
  `exec_reaper.claim_instance`. It then takes a free reserved slot and skips
  only the `older_candidate` FIFO wait. If no reserved slot is free, it
  continues as a normal job: the FIFO wait applies, then a `max_parallel`
  slot. A fast exec therefore never takes a normal slot ahead of an older
  queued job.
- **Chosen:** `borrows_parent_slot` refuses to lend a reserved slot. A nested
  job below a fast-lane holder takes a normal slot.
- **Chosen:** `capacity_view` keeps its exact key set, because it is a wire
  shape that older clients read. `in_use` and `available` count the
  `max_parallel` slots only. `fast_lane_view` (`JobScheduler.fast_lane`)
  reports `fast_lane_slots` and `fast_lane_in_use`. `free_slots` and the
  `queue_details` blocker list also ignore reserved slots.
- **Chosen:** `JobSchedulerPolicy.as_mapping()` includes `fast_lane_slots`
  only when the value is not the default. A default policy keeps the
  three-key shape that older runtimes accept.
- **Chosen:** `sb wp --remote R --stack S [--service SVC] [--timeout N]
  [--json] -- ARGS` replaces its process with `sb host exec --remote R --name
  S --service SVC --timeout N [--json] -- wp ARGS` (`stack_wp_host_exec_argv`).
  The default service is `wordpress`. `--strict-runtime` is forwarded. The
  host exec path keeps its own dispatch, stdin intake, result validation and
  exit code. The default `--timeout 60` gives a server deadline of 85 seconds
  (60 plus `SERVER_POST_COMMAND_SECONDS`), so the call stays in the fast lane.
  A client `--timeout` above 95 seconds leaves it.
- **Rejected:** trust a `fast_lane` flag or a deadline from the submission
  request, because any caller could then skip the queue.
- **Rejected:** put fast-lane jobs ahead of the FIFO order inside
  `max_parallel`, because a stream of short execs could then starve batch
  work.
- **Rejected:** a separate table for reserved leases, because every lease
  reader, the handover code and the stale-lease reap would need a second code
  path, and a rolled-back runtime would not see those leases at all.
- **Rejected:** always emit `fast_lane_slots` in the policy mapping, because
  older runtimes would then refuse the config with
  `job_policy_unknown_key`, and older controllers would refuse a remote's
  policy payload.

### Tolerant remote-WP revision reader

- **Chosen:** the remote WordPress control handler accepts either a matching
  `expected_runtime_revision` or a compatible protocol verdict from
  `verdict.py`. When `--strict-runtime` is set, it keeps strict equality. The
  server change ships and is migrated first. The client then sends the
  protocol compatibility when strict mode is off. Older pinned controllers
  and newer controllers both work against the migrated server.
- **Rejected:** bump `CONTROL_PROTOCOL_SPOKEN`, because a bump forces a
  migrate and refuses every older controller. That is the skew this change
  removes.
- **Rejected:** relax the plan-to-apply checks in `host_memory/remote.py` and
  `cleanup_routine/host.py`, because there the revision binds a reviewed plan
  to the code that applies it. It is not a compatibility check.

## Invariants / Traps

- A fast-lane slot is granted only from the stored job row. Do not read
  eligibility from `row` arguments, provenance passed in by the caller, or a
  client flag.
- The floor and `exec_reaper.claim_instance` checks must stay ahead of the
  fast-lane grant. Do not move the grant above them to make it "faster".
- Reserved slots are negative and normal slots are positive. Any new count
  against `max_parallel` must filter `slot > 0`. Without the filter, short
  execs reduce batch capacity.
- `release_slot` and `adopt_uncovered` work on both kinds unchanged. A
  rolled-back runtime counts reserved rows as normal slots. That is safe:
  admission is stricter until the short execs end.
- `borrows_parent_slot` must keep refusing a reserved holder. Lending one
  would let a long nested job hold a 120-second slot.
- `as_mapping()` must not emit a default `fast_lane_slots`.
- `sb wp --stack` requires `--remote`, and it rejects `--async`,
  `--allow-missing` and `--project-dir`. `--service` and `--json` are valid
  only with `--stack`.
- Tests: `tests/test_fast_lane_exec_and_wp_stack.py`,
  `tests/test_job_scheduler.py`, `tests/test_job_scheduler_nested.py`,
  `tests/test_job_scheduler_policy.py`.

## Pointers

- Code: `sandbox/jobs/scheduler.py:fast_lane_eligible`,
  `sandbox/jobs/scheduler.py:JobScheduler.acquire`,
  `sandbox/jobs/scheduler.py:borrows_parent_slot`,
  `sandbox/jobs/scheduler.py:capacity_view`,
  `sandbox/jobs/scheduler.py:fast_lane_view`,
  `sandbox/config/job_scheduler.py:JobSchedulerPolicy`,
  `sandbox/application/server_cli_exec.py:receive_server_cli_exec`,
  `sandbox/commands/wp.py:stack_wp_host_exec_argv`,
  `sandbox/core/_remote.py` (remote WP revision reader, Task 4.2),
  `mcp/wp-server/server.py` (remote WP handler, Task 4.2).
- Tests: `tests/test_fast_lane_exec_and_wp_stack.py`.
- Related: `docs/plans/2026-12-06-sandbox-turn-efficiency-master-plan.md`
  (Phase 4), `sandbox/remote_runtime/verdict.py`, CLAUDE.md gotcha 28.

## Decision Log

- 2026-12-06: Proposed. Reserved server-exec fast lane, `sb wp --remote
  --stack`, and the tolerant remote-WP revision reader.
