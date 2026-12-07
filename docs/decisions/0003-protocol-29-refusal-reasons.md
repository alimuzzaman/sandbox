---
id: 0003
title: Protocol 29 carries a closed refusal reason, a project-relative locator and busy detail as additive keys
status: accepted
updated: 2026-12-07
paths:
  - sandbox/remote_runtime/protocol.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/commands/jobs_runtime.py
  - sandbox/commands/job_policy.py
  - sandbox/commands/workspaces.py
  - sandbox/application/server_cli_exec.py
  - sandbox/application/server_cli_targets.py
  - sandbox/hosting/host_exec.py
  - sandbox/hosting/server_target_selection.py
  - sandbox/hosting/server_cli_exec_client.py
  - sandbox/transports/remote_jobs.py
  - sandbox/workspaces/checkout.py
  - tests/test_protocol29_refusal_wire.py
  - tests/test_server_exec_reason_contracts.py
  - tests/test_workspace_remote_timeout.py
  - tests/test_remote_runtime_protocol_shapes.py
---

# 0003: Protocol 29 carries a closed refusal reason, a project-relative locator and busy detail as additive keys

## Scope & Non-Goals

Protocol 28 shipped the server-side `reason` classes and the client hints for
server exec target refusals (plan Task 2.2), and the `busy_cause` and
`holder_job_id` keys in the workspace busy refusal (Task 2.4), without putting
the reason on the wire. Protocol 29 does that:

1. The installed `job-start --server-cli-exec-selector` refusal and the
   installed `job-capabilities --inspect-host-target` refusal add an optional
   `reason` and, for a project file, an optional `locator`.
2. The controller reads both, validates them, and passes them to the existing
   `sb host exec` output (`reason`, `locator`, reason-specific `hint`).
3. `busy_cause` and `holder_job_id` are written and read as literal keys, so
   the shape manifest records them on both sides.
4. The `sb workspace --json` error for `workspace_remote_timeout` adds
   `retryable`, `timeout_seconds` and `hint` beside `code` and `message`.

Non-goals: no new refusal code, no change to an outer `code`, no change to the
`job-policy` payload or scheduler shapes (decision 0002), and no change to
which refusals are retried.

## Hard Constraints

- `CONTROL_PROTOCOL_OLDEST_SERVED` stays 1. A v28 controller must read a v29
  server's refusal exactly as before: it keys on `ok`, `status`, `code` and
  `job_id` only, and ignores the added keys.
- A v29 controller must accept a v28 server's refusal, which has no `reason`
  or `locator`, and report the generic hint for its code.
- No raw exception text, server path, argv value or stdin byte reaches the
  wire. `reason` is a member of `server_target_selection.REASONS`. `locator`
  is sent only for `LOCATOR_REASONS` and only when `safe_locator` accepts it
  as a project-relative POSIX path.
- The outer `code` is the contract callers branch on. `reason` refines it and
  never replaces it.

## Decisions & Rejected Alternatives

- **Chosen:** additive optional keys on the existing refusal envelopes,
  validated on both ends with the one closed contract
  (`server_target_selection.target_reason`), because an old controller already
  ignores unknown keys and an old server simply omits them.
- **Chosen:** the transport (`RemoteJobTransport.control`) keeps only a
  token-shaped `reason` and a short string `locator` on
  `RemoteJobTransportError` (`remote_reason`, `remote_locator`); the closed
  validation happens in `ServerTargetRefused`, because the transport must not
  import hosting policy.
- **Chosen:** a separate `host_exec.named_refusal_reason(receipt, code)` beside
  the unchanged `named_refusal(receipt, codes)`, because existing callers and
  tests depend on `named_refusal` returning one code.
- **Rejected:** new refusal codes per cause (for example
  `host_compose_file_drift`), because every existing caller and older
  controller would see an unknown code and fall back to the catch-all.
- **Rejected:** shipping the keys under protocol 28, because the shape guard
  (`tests/test_remote_runtime_protocol_shapes.py`) requires a bump for any
  payload key change, and a migrated runtime must report a version that
  matches what it emits.
- **Rejected:** putting the timeout fields only in the message text (the
  protocol 28 approach), because agents then parse prose to decide whether to
  retry.

## Invariants / Traps

- Validate on read even when the server already validated. A future server may
  send a reason this controller does not know; it must become `(None, None)`,
  not an error and not a pass-through.
- `reason` is kept only for outer codes in `TARGET_REASON_CODES`. Do not widen
  that set without a hint for each new pair in `server_cli_exec_client._fail`.
- Keep `busy_cause`, `holder_job_id`, `reason` and `locator` as literal keys in
  dict literals, subscripts and `.get()` calls. Moving them behind a module
  constant hides them from `sandbox/remote_runtime/shapes.py` and looks like a
  harmless tidy-up.
- A refusal without a reason must keep the v28 key set exactly
  (`ok`, `code`, `status`, `error` for `job-start`; plus `schema_version` for
  `job-capabilities`).
- Tests: `tests/test_protocol29_refusal_wire.py` (server handler to controller
  parser, v28 and malformed cases, busy detail shapes),
  `tests/test_server_exec_reason_contracts.py`,
  `tests/test_workspace_remote_timeout.py`,
  `tests/test_remote_runtime_protocol_shapes.py`.

## Pointers

- Code: `sandbox/commands/jobs_runtime.py:cmd_job_start`,
  `sandbox/commands/job_policy.py:cmd_job_capabilities`,
  `sandbox/hosting/host_exec.py:named_refusal_reason`,
  `sandbox/application/server_cli_exec.py:submit_server_cli_exec`,
  `sandbox/application/server_cli_targets.py:observe_server_cli_target`,
  `sandbox/transports/remote_jobs.py:RemoteJobTransport.control`,
  `sandbox/workspaces/checkout.py:busy_detail`,
  `sandbox/commands/workspaces.py:cmd_workspace`
- Related: `docs/plans/2026-12-06-sandbox-turn-efficiency-master-plan.md`
  (Protocol 28 Rollout Notes), `docs/remote-transport-status.md`,
  decision 0002 (v28 key sets that stay unchanged)

## Decision Log

- 2026-12-07: Proposed. Bump to protocol 29 and put refusal reason, locator,
  busy detail and workspace timeout fields on the wire as additive keys.
- 2026-12-07: Accepted after independent read-only review (aligned `job-capabilities`
  reason gating with `TARGET_REASON_CODES`).
