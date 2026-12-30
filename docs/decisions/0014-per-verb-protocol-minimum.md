---
id: 0014
title: Remote jobs accept a runtime behind the global protocol when the job payloads are unchanged
status: proposed
updated: 2026-12-30
paths:
  - sandbox/remote_runtime/verdict.py
  - sandbox/remote_runtime/shapes.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/resources/detached.py
  - sandbox/readiness/rows.py
  - sandbox/readiness/check.py
  - sandbox/transports/remote_jobs.py
  - sandbox/application/workspace_service.py
  - sandbox/resources/cleanup_routine/host.py
  - sandbox/commands/resources.py
  - sandbox/resources/context.py
  - docs/remote-job-runtime.md
  - docs/resource-monitoring.md
  - tests/test_remote_runtime_verdict.py
  - tests/test_remote_runtime_protocol_shapes.py
  - tests/test_readiness.py
  - tests/test_workspace_runtime.py
  - tests/test_cleanup_routine_cli.py
  - tests/test_cleanup_routine_units.py
  - tests/test_joined_revision_reconnect.py
  - tests/test_tolerant_remote_wp_revision.py
---

# 0014: Remote jobs accept a runtime behind the global protocol when the job payloads are unchanged

## Scope & Non-Goals

Three checks refused routine work after a controller update or another
controller's migrate, although the work did not need what they checked (audit
`fragile-gates-audit-20261210`, findings 5, 8 and 10):

- Readiness `runtime_compatibility` and the remote workspace preflight refused
  every remote job with `protocol_newer` when the controller spoke a newer
  protocol than the runtime, even when the bump was for another verb
  (incident af713d53: an auto-update to 31 blocked every `job-start`; 32-36
  were share, sign-in, push-local, containerd and share-gate changes).
- `sb resources routine --enable` required the runtime revision to equal the
  operator's (incident 244fbbaa).
- An identity read (`authenticated_target_identity`, used by `host apply`,
  `host image *`, recovery and `remote rebind`) required the live revision to
  equal this controller's registered one after the verdict had admitted it.
  Joined remotes healed by rewriting the record; other remotes stayed refused.

Non-goals: no protocol bump, no change to any payload, no change to strict
mode, no change to checks that bind a remote-written artifact to its writer
(spec 061 FR-004: receipts, delivery traces, host-memory apply plans).
`sb remote service status` still reports the global verdict.

## Hard Constraints

- A newer controller must not send a payload an older runtime cannot read.
  The shape guard (`shapes.py`) is the only record of which keys each
  protocol carries, so the per-verb minimum is derived from it.
- Older runtimes keep their own checks. `expected_runtime_revision` stays a
  required field of the routine request, because hosts installed before this
  change still require it and refuse a difference until migrated once.
- Strict mode (`--strict-runtime`, `SANDBOX_STRICT_RUNTIME=1`) keeps the exact
  revision rule everywhere (spec 061 FR-008).

## Decisions & Rejected Alternatives

- **Chosen: per-verb minimum recorded by the shape writer.**
  `shapes.VERB_SOURCES["job.exec"]` names the sources of the job and workspace
  payloads (`remote_jobs`, `remote_workspaces`, `remote_sync`, `acceptance`,
  `remote_materialization`, `workspaces/content`, `storage_floor`, the runtime
  producers) plus every `receipt:` shape, and every CLI flag constant in
  those sources (argv is not a payload key, but a flag a newer controller
  sends fails an older `sb` the same way). `VERB_ARGV_SOURCES["job.exec"]`
  adds, for flags only, the modules that build a readiness-gated job's remote
  argv (`commands/e2e`, `ci`, `debug`, `runtime`, `lifecycle`,
  `resources/detached`, the MCP job tools) and the runtime parsers
  (`sandbox/cli.py`); a test fails when a module that calls `require_ready`
  is in neither list. `--write` stores `verbs.job.exec = {digest, files,
  since}` in `control_shapes.json`; `since` stays while the digest is
  unchanged and moves to the current protocol when it changes. A changed
  digest under the protocol the manifest already records is refused like a
  changed shape: runtimes installed at that protocol before the change would
  otherwise be admitted for a flag they lack. The shape test fails when the
  recorded digest or file list is stale, so the minimum cannot drift. Adding
  a file to a verb sets `since` to the current protocol; lower it only from
  the manifest history. `verdict.admitted(status, verb)` admits a
  `protocol_newer` verdict when strict mode is off, the validated installed
  protocol is at least `since`, and the runtime still serves this controller.
  Readiness and the workspace preflight pass `"job.exec"`; every other caller
  passes no verb and keeps the global rule.
- **Initial minimum: 33.** Computed from the `control_shapes.json` history
  by recomputing the digest at each protocol's manifest commit from that
  commit's recorded shapes and sources: protocols 33 to 36 match today's; 32
  differs. The payload keys alone have matched since 31; the runtime parser
  gained `sb workspace --checkout/--include` at 33. The controller does not
  send those flags, so 31 would also be safe, but the rule takes the
  cautious value. Adding the argv modules left it at 33 (their flag
  constants are the same at every manifest commit from 33 on, once
  `detached.py`'s generated `--thorough/--deep/--fast/--refresh` are read as
  the literals they now are).
- **Rejected: a hand-kept table** (`REQUIRED_PROTOCOL = {"job.exec": 28, ...}`
  as the audit sketched). Nothing would fail when a job payload changed and
  the table did not.
- **Rejected: per-verb minimums for other verbs now.** Their callers do not go
  through readiness, and push-local, recovery and host memory still run
  `_require_compatible_runtime` with the global rule. A verb can be added to
  `VERB_SOURCES` when a caller needs it.
- **Chosen: the routine host accepts any operator revision** (finding 5). The
  timer runs the host's installed `sb`, and `validate_request` refuses any
  field the host does not know. Decision 0002 kept this check as a
  plan-to-apply binding, but the enable request carries no plan: only
  cadence, timeout, delay and exclusion globs. Each run plans its reclaim on
  the host at run time (`cleanup_routine/run.py`) with the code that applies
  it. This supersedes spec 061 FR-005 for cleanup-routine enable, as
  decision 0002 did for remote WP-CLI. In strict mode the controller checks
  the verdict before sending enable.
- **Chosen: an unjoined identity read binds to the proven live revision**
  (finding 10). On `remote_runtime_revision_mismatch`, the controller probes
  the selected unit; when the verdict admits it and it reports a valid
  `installed_runtime_revision`, the one read is retried against that revision.
  The registration is not rewritten, the marker and machine pin are still
  compared, and `host_memory/remote.py` keeps its exact comparison, so apply
  plans stay bound to the revision they were made for.
- **Rejected: dropping the revision equality in `validate_response`.** It also
  guards host-memory apply, whose plans are revision-bound (FR-004).
- **Rejected: removing the `joined(record)` condition** (the audit's smaller
  option). `adopt_compatible_join_revision` requires the tailnet join pins and
  refuses every other record.
- **Chosen: a live capability check for unjoined runtimes with no declaration.**
  In non-strict mode, job readiness admits an undeclared runtime at a different
  revision only when its installed CLI reports the required execution, retained
  receipt and measured source contracts. The answer must match the registered
  ownership marker, and its revision must match both the registration and the
  service status observation. Joined runtimes use their normal compatibility
  checks. Strict checks probe again instead of reusing a non-strict result.

## Invariants / Traps

- A job payload key, receipt or CLI flag change in a `job.exec` file needs a
  `CONTROL_PROTOCOL_SPOKEN` bump; `--write` and the shape test refuse
  otherwise. Build remote argv flags as string literals, never `f"--{name}"`,
  or the digest cannot see them.
- `host image push-local` runs readiness, so readiness no longer refuses a
  `protocol_newer` runtime there; its identity read still applies the global
  rule before any transfer, with a less specific message.
- Readiness proofs are reused for 300 s keyed by the registered revision and
  generation, not by the controller's protocol (unchanged by this decision).

## Decision Log

- 2026-12-10: proposed with the fixes for audit findings 5, 8 and 10.
- 2026-12-10: review fixes: argv modules count for `job.exec`, a verb change
  under a recorded protocol is refused, behaviour tests use fixed numbers.
- 2026-12-29: add live job capability evidence for older unjoined SSH runtimes.
- 2026-12-29: record protocol 41 for the revised command shapes. Mailpit
  inbox sharing requires its own advertised server capability.
- Format 11 preserves the protocol 40 job execution minimum. Compare the
  parent and current manifests with the same fingerprint algorithm. Exclude
  local download bookkeeping, validation of the existing job and stream
  labels on protocol 40 output pages, controller transport options, and the CLI
  parser flags for managed desktop and negotiated inbox sharing. Retain
  every field of the inline artifact response and all remote argv flags.
- 2026-12-30: decision 0030 adds the verb `server.cli` for joined host commands.
- 2026-12-30: decision 0031 leaves the parser flag `--no-source` out of the verb
  digests. The controller reads it and never sends it.
