---
id: 0002
title: Reserved server-exec fast-lane slots and a tolerant remote-WP revision reader
status: accepted
updated: 2026-12-24
paths:
  - sandbox/jobs/scheduler.py
  - sandbox/config/job_scheduler.py
  - sandbox/application/server_cli_exec.py
  - sandbox/commands/wp.py
  - sandbox/hosting/server_cli_dispatch.py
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
   path accepts an exact runtime revision match, or a revision skew when the
   controller declares a `CONTROL_PROTOCOL_SPOKEN` that the runtime serves.
   `--strict-runtime` keeps exact equality. Only controllers from this
   release declare a protocol; see the rollout section.

Non-goals:

- No new authority. The fast lane changes the queue order only.
- No protocol bump. `CONTROL_PROTOCOL_SPOKEN` stays at 28. The `/wp-cli`
  request gains optional keys that older runtimes ignore, and an exact-match
  response keeps the v28 shape key for key. The `jobs.scheduler` block, the
  `job-policy` payload and `capacity_view` keep their v28 key sets.
- No change to the exact-revision checks that bind a plan to its apply:
  `sandbox/resources/host_memory/remote.py` and
  `sandbox/resources/cleanup_routine/host.py` stay strict.
- No fast lane for nested jobs, batch jobs, or any job kind other than the
  original server exec and the short `host follow` control commands below.

## Hard Constraints

- A runtime from before this decision refuses unknown `jobs.scheduler` keys,
  in its own config and in a policy payload that a remote returns
  (`normalize_job_scheduler`). The policy must keep the three keys
  `max_parallel`, `min_free_memory_mb` and `min_free_disk_mb` on every wire
  and in every config write, whatever the fast-lane setting.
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

- **Chosen:** the environment variable `SANDBOX_JOB_FAST_LANE_SLOTS` on the
  host that owns the job registry sets the reserved slots (default `2`,
  range `0..4`, read by `fast_lane_slots_from_env` at each admission). It is
  not a `jobs.scheduler` key. An invalid value reserves no slots and
  `fast_lane_view` reports `job_policy_invalid_fast_lane_slots`; normal
  admission is unaffected. Reserved slots are stored as negative slot numbers
  `-1..-N` in `host_capacity_leases`. A job is eligible only when its stored row is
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
  `max_parallel` slots only. `fast_lane_view` (`JobScheduler.fast_lane`) is a
  server-local inspection helper that reports `fast_lane_slots`,
  `fast_lane_in_use` and `fast_lane_error`; no `job-policy` or capacity
  payload carries it. `free_slots` and the `queue_details` blocker list also
  ignore reserved slots.
- **Chosen:** `JobSchedulerPolicy` has only the three v28 fields, so
  `as_mapping()`, the persisted `jobs.scheduler` block and the `job-policy`
  payload never carry `fast_lane_slots`. `normalize_job_scheduler` refuses
  the key with `job_policy_unknown_key`, as a v28 runtime does.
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
- **Rejected:** a `jobs.scheduler.fast_lane_slots` key, emitted always or
  only when not the default. Once an operator set it, the key was in
  `sandbox.local.yml`: a rolled-back runtime then refused its own config with
  `job_policy_unknown_key` and stopped admitting jobs, and an older pinned
  controller refused the remote's `job-policy` payload. The environment
  variable has neither failure: an older runtime ignores it.

### Follow control commands (2026-12-09)

- **Chosen:** a top-level server CLI job (`workspace_label='server-cli'`)
  whose stored fixed argv is `<installed sb> host follow
  status|pause|resume|run-now|kick|key ...`, whose provenance carries
  `server_cli.target_identity` (recorded only by the fixed server CLI
  contract in `job-start --server-cli`), and whose `deadline_seconds` is 1 to
  120 is fast-lane eligible on the same terms as a short server exec. These
  commands only read or flag the follow store; on a busy server a `follow
  status` sat at queue position 4 behind follow builds.
  `FAST_LANE_CONTROL_COMMANDS` in `sandbox/jobs/scheduler.py` is the list.
- **Chosen:** the controller submits those commands with a 120-second
  deadline when no `--timeout` is given (`server_cli_dispatch`), and stages
  the fixed one-file control source instead of the current checkout.
- **Rejected:** `follow add` and `follow remove`. They clone or delete
  repositories and timer units and can outlast 120 seconds.
- **Rejected:** matching on the caller's request. The argv and deadline are
  read from the accepted row, as for server exec.

### Tolerant remote-WP revision reader

- **Chosen:** the remote WordPress control handler (`_remote_wp_contract`)
  accepts a matching `expected_runtime_revision`, or a skew when the request
  carries a `control_protocol` that `verdict.py` finds compatible. The
  service receipt must still match the live runtime in both cases. With
  `strict_runtime: true` in the request it keeps strict equality.
- **Chosen:** an exact match returns the v28 response unchanged, with no
  `revision_check` key. Only a skew bridged by a compatible protocol adds
  `"revision_check": "protocol"`. The controller accepts an attested
  revision other than its own only with that marker and outside strict mode.
- **Chosen:** `remote_wp_cli` sends `control_protocol` (`local_protocol()`)
  in normal mode, and sends `strict_runtime: true` instead when strict mode
  is requested (`--strict-runtime` or `SANDBOX_STRICT_RUNTIME=1`).
- **Rollout, as it behaves:**
  - An older pinned controller sends no `control_protocol`. Against a
    migrated runtime at the same revision it succeeds and gets the exact v28
    response. At a different revision it is refused with
    `runtime_revision_mismatch` before dispatch, exactly as before. It gains
    cross-revision access only by upgrading.
  - A controller from this release against a runtime that is not migrated:
    the runtime ignores `control_protocol` and `strict_runtime`. The call
    succeeds at the same revision and is refused with
    `runtime_revision_mismatch` before dispatch on a skew.
  - A controller from this release against a migrated runtime on another
    revision succeeds when its protocol is served. It is refused with
    `runtime_protocol_incompatible` when the protocol is not served, and with
    `runtime_revision_mismatch` in strict mode. Neither refusal dispatches.
  - No order of migration and upgrade lets a skewed call run without an
    exact revision or a compatible-protocol verdict.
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
- `JobSchedulerPolicy`, `as_mapping()`, the `jobs.scheduler` block, the
  `job-policy` payload and `capacity_view` keep their v28 key sets. A new
  fast-lane setting goes in the environment or a server-local view, never
  into those shapes, until a protocol bump says otherwise.
- `/wp-cli` adds `revision_check` only on a protocol-bridged skew. An exact
  match keeps the v28 response key for key.
- `sb wp --stack` requires `--remote`, and it rejects `--async`,
  `--allow-missing` and `--project-dir`. `--service` and `--json` are valid
  only with `--stack`.
- Tests: `tests/test_fast_lane_exec_and_wp_stack.py`,
  `tests/test_job_scheduler.py`, `tests/test_job_scheduler_nested.py`,
  `tests/test_job_scheduler_policy.py`,
  `tests/test_tolerant_remote_wp_revision.py` (`TestRolloutMatrix`; the
  server cells need `mcp/wp-server/.venv/bin/python`).

## Pointers

- Code: `sandbox/jobs/scheduler.py:fast_lane_eligible`,
  `sandbox/jobs/scheduler.py:JobScheduler.acquire`,
  `sandbox/jobs/scheduler.py:borrows_parent_slot`,
  `sandbox/jobs/scheduler.py:capacity_view`,
  `sandbox/jobs/scheduler.py:fast_lane_view`,
  `sandbox/config/job_scheduler.py:JobSchedulerPolicy`,
  `sandbox/config/job_scheduler.py:fast_lane_slots_from_env`,
  `sandbox/application/server_cli_exec.py:receive_server_cli_exec`,
  `sandbox/commands/wp.py:stack_wp_host_exec_argv`,
  `sandbox/core/_remote.py` (remote WP revision reader, Task 4.2),
  `mcp/wp-server/server.py` (remote WP handler, Task 4.2).
- Tests: `tests/test_fast_lane_exec_and_wp_stack.py`,
  `tests/test_tolerant_remote_wp_revision.py`.
- Related: `docs/plans/2026-12-06-sandbox-turn-efficiency-master-plan.md`
  (Phase 4), `sandbox/remote_runtime/verdict.py`, CLAUDE.md gotcha 28.

## Decision Log

- 2026-12-06: Proposed. Reserved server-exec fast lane, `sb wp --remote
  --stack`, and the tolerant remote-WP revision reader.
- 2026-12-06: Review fixes. The fast-lane slot count moved from
  `jobs.scheduler` to `SANDBOX_JOB_FAST_LANE_SLOTS`, so rollback and older
  controllers see only the v28 policy shape. `/wp-cli` keeps the v28
  response on an exact match. The rollout section now states that older
  controllers stay exact-revision only.
- 2026-12-09: Short `host follow` control commands
  (`status|pause|resume|run-now|key`) join the fast lane, judged from the
  stored row's argv, binding marker and deadline.
- 2026-12-10: Decision 0014 removes the exact-revision check from
  cleanup-routine enable (`cleanup_routine/host.py`). The enable request
  carries cadence, timeout, delay and exclusion globs, not a reviewed plan;
  each run plans on the host at run time with the code that applies it.
  `host_memory/remote.py` stays strict.
- 2026-12-10: The drain no longer skips a queued fast-lane job while every
  normal slot is held, so a freed reserved slot reaches it without a status
  read. Reserved fast-lane slots stay -1..-4; decision 0015 adds a short lane
  numbered from -101.
- 2026-12-22: `host follow status` no longer needs the lane on a current
  runtime. It changes nothing, so the installed owner reads its follow store
  directly (`host_follow.status_here`), and a controller asks for that read
  over its transport. The controller checks the machine identity and marker in
  the reply before it shows anything. It stays in the lane's command list for
  older controllers and older runtimes, which still run it as a job.
- 2026-12-24: `host follow kick` joins the lane's command list. It is more than
  a flag: its job runs the timer's poll for one follow, in a transient systemd
  unit that ends after 100 s, and returns what the poll found. It fits the
  120 s limit, and the wait for the build stays with the caller, so no slot is
  held for it. An older runtime does not know the command and refuses it.
