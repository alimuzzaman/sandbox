---
id: 0030
title: Joined host commands accept a runtime behind the global protocol when their payloads are unchanged
status: accepted
updated: 2026-12-30
paths:
  - sandbox/remote_runtime/shapes.py
  - sandbox/remote_runtime/control_shapes.json
  - sandbox/remote_runtime/join_revision.py
  - sandbox/resources/context.py
  - sandbox/resources/runtime_mismatch.py
  - sandbox/application/server_cli.py
  - sandbox/application/server_cli_grammar.py
  - sandbox/application/server_cli_exec.py
  - sandbox/application/server_cli_targets.py
  - sandbox/core/_remote.py
  - sandbox/hosting/command_options.py
  - sandbox/hosting/server_cli_dispatch.py
  - sandbox/hosting/server_cli_here.py
  - tests/test_joined_protocol_40_receiver.py
  - tests/test_joined_revision_reconnect.py
  - tests/test_revision_mismatch_message.py
  - tests/test_remote_runtime_protocol_shapes.py
  - tests/test_server_cli.py
  - tests/test_server_cli_not_sent.py
  - tests/test_host_here.py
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
| `host plan`, `status`, `diagnose`, `recover`, `retire-delivery`, `refresh-front-door`, `destroy`, `apply`, `stack`, `follow`, `tailnet-name` sent through `dispatch_server_cli`, when the recorded grammar covers the complete argv and the shared argument rules do not refuse it | `server.cli` |

These keep the global rule and stay refused at `protocol_newer`:

- every other command through `dispatch_server_cli` (`publisher-proof`, secret
  metadata, previews) and `host` with an option before its action;
- a listed `host` command with an option, abbreviation or choice that is not in
  the recorded grammar, for example `--inbox`;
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
  answer must repeat the registered machine, marker and revision.
- **The complete argv is checked against a recorded grammar.** `verbs.server.cli.grammar`
  in `control_shapes.json` is the closed list of `host` arguments at the
  minimum: options, whether each takes a value, value types, choices,
  positionals and exclusive groups. It was read from the parser of `aba3a1b11`.
  `server_cli_grammar.uncovered` parses the final argv with it, after the
  dispatcher has added its own `--server-cli-*` options, so abbreviations
  (`--inb`) and `--flag=value` resolve as they would on the server. One list
  serves all listed actions, because the installed parser is one flat parser. A
  flag added later is outside the list until the minimum moves.
- **What happens to argv outside the grammar.** The command gets no verb, so the
  global rule applies: a runtime at the controller's protocol receives it, an
  older one is refused with the name of the argument. The live protocol is
  known only from the identity read, so that read still happens. Capability
  reads, source staging and submission do not.
- **The server's parser is not the guard.** It refuses an unknown flag only
  after the source was staged, which is already a change on the server.
- **What the server refuses from the arguments alone is refused here first.**
  The grammar says that an argv is spelled correctly, not that `cmd_host` runs
  it: `host apply build-local` and `host plan --all` parse, and were refused
  only after the source was staged. The rules that need nothing but the parsed
  arguments are therefore functions in `sandbox/hosting/command_options.py`:
  an option or second word of another action, `--all`, the explicit target of
  `recover`, `retire-delivery` and `destroy`, and what `stack` asks for first
  (`--plan` or `--confirm`, `--template`, `--name`). `cmd_host`, the action's
  handler, the dispatcher and `--here` call the same functions.
- **Where they run.** The controller checks shared argument rules before staging
  when doing so preserves the established refusal code and its precedence. Rules
  whose result depends on the selected target, manifest or host state run where
  that information is authoritative. So the dispatcher first checks only what
  `cmd_host` checks first for every remote. The other rules follow after the
  registration says that the remote is joined, and after the direct read of
  `follow status`, which never applied them. A remote that is not joined keeps
  the order and the codes of `cmd_host`. `--here` checks them on the way to a
  job, not for its direct reads, and answers a missing `stack` requirement with
  `stack_confirmation_required`, as the job did.
- **How the rules stay aligned with the deployed receiver.**
  `test_the_installed_handler_refuses_the_same_commands` runs the refused
  commands through the CLI of `aba3a1b11` and expects the same refusals, so the
  controller refuses nothing in that list which the deployed handler would
  have run. One more refusal is checked on the controller only, because the
  deployed handler reports it after it has read the host: `stack limits` without
  `--confirm`. A `--min-free-gb` that is no disk size (negative, not a number or
  too large to count in bytes) is left to the server, because the deployed
  handler fails on that number before it asks for `--confirm`; a later one
  refuses it with `stack_limits_invalid`.
  `test_a_number_that_is_no_disk_limit_keeps_its_own_refusal` compares both.
  `test_the_installed_handler_reads_the_manifest_before_these_options` compares
  the answers to `retire-delivery` and `--local-images` with a bad and a good
  manifest.
  `test_a_command_the_server_refuses_from_its_arguments_is_never_sent` expects
  no identity read, staging or submission for all of them.
- **Refusals that stay on the server.** A rule that reads a manifest, a
  template, the state of the host or its records is not mirrored, because only
  the server's copy is right: a wrong environment, an unknown stack, the owner
  of a stack. Nor is a rule that the server reaches only after such a read,
  because the refusal it gives first would change. `retire-delivery` without its
  request id or `--confirm` and a `--local-images` value that is not a digest are
  therefore sent: the server first says whether the manifest is valid and, with
  `--name` or `--target`, whether that target exists (`host_target_unknown`). The
  same goes for values that a handler judges together with those: the recovery
  identifiers of `recover`, whose refusal names the target from the manifest, and
  `--ttl`, `--lifetime` and `--copy` of `stack up`. These still cost a staged
  source and a failed job, as before.
- **`--timeout` sets the job deadline.** For retained hosting jobs, the
  controller removes it from the inner command only where the deployed handler
  rejects it. It preserves the existing inner argv for `follow` and server-held
  `tailnet-name` requests that previously carried the option, so their request
  IDs remain replayable. A value below one second is refused on the joined
  submission and owner-host job paths. The direct reads submit no job, so they
  neither use nor refuse the option: `follow status`, and what `--here` answers
  itself.
- **`--inbox` and `--desktop-managed` stay out of the digest.** No job builder
  sends them. Counting them would move the minimum to 41 for commands that do
  not use them; the grammar refuses them for the commands that do.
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
- Never edit the recorded grammar by hand. `shapes --write` keeps it while
  `since` stays and reads it from the current parser when `since` moves to the
  current protocol. A missing grammar, or one of another protocol, covers nothing.
- The grammar knows spelling, not meaning. An existing `host` option whose
  effect changes needs a protocol bump like a changed payload.
- A new refusal in `cmd_host` that needs only the parsed arguments belongs in
  `command_options.py` with a line in `REFUSED`
  (`tests/test_joined_protocol_40_receiver.py`). It must not refuse a command
  that the deployed runtime still accepts.
- Do not pass a verb from a caller that writes host files or binds an artifact
  to the runtime.
- `runtime_mismatch.mismatch_message` prints states, integers and hex values
  only, and never tells an older controller to migrate.

## Pointers

- Code: `sandbox/resources/context.py:authenticated_target_identity`,
  `sandbox/application/server_cli.py:_admission`,
  `sandbox/application/server_cli_grammar.py:uncovered`,
  `sandbox/hosting/command_options.py:refusal_before_dispatch`
- Tests: `tests/test_joined_protocol_40_receiver.py`, `tests/test_joined_revision_reconnect.py`,
  `tests/test_server_cli.py:AdmissionVerbTests`

## Decision Log

- 2026-12-30: proposed with the fixes for the runtime revision reports.
- 2026-12-30: review found that an action name alone admitted a protocol 41 flag
  (`--inbox`), which the server refused only after staging. The complete argv is
  now checked against the recorded protocol 40 grammar.
- 2026-12-30: review found that a covered argv could still be one the server
  refuses from its arguments after staging. Those rules are now shared, and a
  test compares them with the deployed handler.
- 2026-12-30: review found that checking them before the registration was read
  replaced established refusal codes, and that dropping `--timeout` everywhere
  changed the request identity of `follow` and `tailnet-name`. Both are limited
  as described above.
- 2026-12-30: review found that the early checks of `retire-delivery` and
  `--local-images` hid the server's answer about an invalid manifest. They went
  back to the server.
- 2026-12-30: accepted by an independent review.
