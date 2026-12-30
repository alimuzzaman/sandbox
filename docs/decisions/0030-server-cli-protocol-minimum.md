---
id: 0030
title: Joined host commands accept a runtime behind the global protocol when their payloads are unchanged
status: proposed
updated: 2026-12-30
paths:
  - sandbox/remote_runtime/shapes.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/remote_runtime/join_revision.py
  - sandbox/resources/context.py
  - sandbox/resources/runtime_mismatch.py
  - sandbox/application/server_cli.py
  - sandbox/application/server_cli_exec.py
  - sandbox/application/server_cli_targets.py
  - sandbox/core/_remote.py
  - tests/test_joined_revision_reconnect.py
  - tests/test_revision_mismatch_message.py
  - tests/test_remote_runtime_protocol_shapes.py
  - tests/test_server_cli.py
---

# 0030: Joined host commands accept a runtime behind the global protocol when their payloads are unchanged

## Scope & Non-Goals

Extends 0014 from `job.exec` to one more verb, `server.cli`: the path a joined
Tailnet remote uses for `sb host exec` and for `sb host` commands sent as one
retained server job. Both start with an identity read
(`authenticated_target_identity`), which applied the global rule. A controller
that speaks protocol 41 was therefore refused by a protocol 40 runtime, although
`job-start` to the same remote was admitted.

It also makes `sb remote service status` report such a runtime. For a joined
remote whose live revision had changed, the read raised the mismatch it was
asked to describe, and a migrate plan starts with that read.

Non-goals: no protocol bump, no changed payload, receipt, job flag or remote
argv, no change to the installed side, and no change to strict mode.

## What is admitted

An installed runtime that is behind the controller (`protocol_newer`), when its
protocol is at least `verbs.server.cli.since` in `control_shapes.json`, now 40,
and it declares that it serves this controller. Today that is one pair:
controller 41 with runtime 40.

| Command on a joined remote | Verb |
|---|---|
| `host exec`: target observation, submission, result read | `server.cli` |
| `host plan`, `status`, `diagnose`, `recover`, `retire-delivery`, `refresh-front-door`, `destroy`, `apply`, `stack`, `follow`, `tailnet-name` sent through `dispatch_server_cli` | `server.cli` |

These keep the global rule and stay refused at `protocol_newer`:

- every other command through `dispatch_server_cli` (`publisher-proof`, secret
  metadata, previews) and `host` with an option before its action;
- hosted commands on a remote that is not joined, where the controller writes
  host files itself instead of asking the installed CLI;
- `host image push-local`, server delivery and source repair, exposure
  identity, hosted and Postgres recovery, and host memory plans;
- `sb wp --remote`, which the installed server decides.

`protocol_too_old`, `exact_only`, `unknown` and strict mode are never widened.

## Hard Constraints

- A newer controller must not send what an older runtime cannot read.
- An identity read still proves the same ownership marker, machine and live
  revision. The verb changes only which protocol verdict is accepted.

## Decisions & Rejected Alternatives

- **Chosen: a recorded minimum, as in 0014.** `VERB_SOURCES["server.cli"]` is
  every `job.exec` source, because the command travels through the job
  transport, plus the four server CLI modules. `VERB_ARGV_SOURCES` is the same
  as for `job.exec`. The digest excludes only keyword arguments of local calls
  in `server_cli.py` (`budget_seconds`, `deadline`), by exact site.
- **Why the minimum is 40.** The writer records a new verb at the current
  protocol. The value was lowered by the method of 0014: run the current
  fingerprint code over older trees. The digest and flag list at the protocol
  40 manifest commit (`a1a3c4ccc`) and at `aba3a1b11`, a deployed protocol 40
  runtime, equal the current ones. At protocol 39 (`6e030b85f`) they differ,
  because job list receipts and metric reads changed, so 39 stays refused.
- **What the digest cannot see is negotiated.** The dispatch asks
  `job-capabilities` for named contracts before it submits, and refuses when
  one is missing. `host exec` needs the exact exec and capture contracts. The
  answer must repeat the registered machine, marker and revision. A `host` flag
  the older CLI does not know is refused by its argument parser before any
  effect, which already holds for two revisions of one protocol.
- **An allowlist of actions, not every command.** A new action has to be added
  on purpose.
- **Adopting the live revision.** `reconnect_join_record` records the observed
  revision for an admitted verb. This grants nothing: the revision still
  differs from the controller's, so each later command repeats its own check.
- **Status without adoption.** When the runtime serves this controller for no
  verb, the status read binds to the live revision for that one answer and
  writes no registration. Another machine or marker is still an error.
- **Rejected: call the global rule with `job.exec`.** The job digest does not
  cover the server CLI modules, so a change there would pass unnoticed.
- **Rejected: admit host memory and recovery too.** Their plans and receipts are
  bound to the runtime that wrote them (spec 061 FR-004).

## Invariants / Traps

- A payload key or flag change in a `server.cli` source needs a
  `CONTROL_PROTOCOL_SPOKEN` bump. The next such change moves `since` and the
  pair above stops being admitted until the remote is migrated.
- Do not pass a verb from a caller that writes host files or binds an artifact
  to the runtime.
- `runtime_mismatch.mismatch_message` prints states, integers and hex values
  only, and never tells an older controller to migrate.

## Pointers

- Code: `sandbox/resources/context.py:authenticated_target_identity`,
  `sandbox/application/server_cli.py:_admission_verb`
- Tests: `tests/test_joined_revision_reconnect.py`,
  `tests/test_server_cli.py:AdmissionVerbTests`

## Decision Log

- 2026-12-30: proposed with the fixes for the runtime revision reports.
