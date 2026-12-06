---
id: 0001
title: Host apply reserves under a brief global lock and runs effects under the target lock only
status: proposed
updated: 2026-12-06
paths:
  - sandbox/hosting/recovery/**
  - sandbox/hosting/state_partition/**
  - sandbox/commands/hosting.py
  - sandbox/hosting/destroy.py
  - sandbox/commands/host_stack.py
  - tests/test_hosting_state_lock_reservation.py
  - tests/test_pre_effect_claim_release.py
---

# 0001: Host apply reserves under a brief global lock and runs effects under the target lock only

## Scope & Non-Goals

Covers how `sb host apply`, `sb host destroy` and `sb host stack up` share
the controller hosting state (`runtime/hosts.json` plus the spec 060
per-target files under `runtime/host-targets/`):

- which facts stay serialized by the global `state.lock`;
- which facts are per target and guarded by the target effect lock
  (`target_mutation_port(...)`, `runtime/hosting/locks/<sha256>.lock`);
- the three-phase reserve, effects, commit/drop shape of `host apply`;
- when a failed apply or a refused stack submission may free its claims.

Not covered: the per-remote registration lock (`registered_remote_lock`),
which still spans the whole apply so a re-registration cannot repoint a
remote mid-delivery; recovery (`RecoveryService`) and image activation lock
shapes, which are unchanged; converting remaining remotes to spec 060
per-target files (`sb host convert-state` stays the operator step).

## Hard Constraints

- `hosts.json` is one shared document. Any whole-document write from a view
  loaded before the last global-lock release can replace another target's
  record or a top-level key (`coverage_release_pending`, `version`).
- Loopback ports are a per physical host namespace. Two remote names can
  point at the same machine, so two applies can run at once even though each
  holds its own registration lock.
- Spec 054: an outcome that is not known (acceptance unknown, lost reply,
  missing evidence, fenced target) stays fenced until recovery settles it.
  Absence of evidence never clears a fence.
- Spec 071: a hostname another project holds on the remote is refused before
  any effect.
- Existing remotes run older controllers. The new `apply_reservation` field
  lives inside one target record; older readers ignore it and older writers
  keep it (records are carried as opaque mappings).

## Decisions & Rejected Alternatives

- **Chosen: global facts under the global lock, briefly.** These stay
  serialized by `state.lock`: loopback port allocation, cross-project
  hostname ownership, shared-coverage owner conflicts, the reservation
  record itself, and top-level metadata (`version`,
  `coverage_release_pending`, the spec 060 conversion record).
- **Chosen: per-target facts under the target lock.** A target's runtime,
  edge, DNS rows, delivery checkpoints and coverage claims change only while
  its effect lock is held. Every mid-apply checkpoint is a fresh
  read-and-patch of that one record (`RecoveryRepository.commit_target`,
  reached through `target_scoped(...)._write`) under a brief global lock,
  checked against the record this writer last committed. A different record
  on disk is `generation_conflict`, never an overwrite.
- **Chosen: three phases in `host apply`.** Take the target lock first.
  Phase A (global lock): reload, re-run the coverage-owner, hostname and
  in-flight reservation checks, allocate the port against every saved record
  and every other target's pending reservation (`reservation_view`), persist
  `apply_reservation` (port, hostnames, operation id, machine identity,
  record generation and hosting-operation digest), release. Phase B (target
  lock only): builds, Compose, health, edge, DNS. Phase C (global lock):
  drop the reservation on success, or on failure only with pre-effect proof.
- **Chosen: release only on authoritative pre-effect proof.** A failed apply
  frees its reservation when admission never started (`refused`), or when a
  delivery attempt exists that holds no reservation and recorded no effect
  (`not_accepted`, `effects_started: False`); in both cases the reservation
  must still be this exact one and the record's generation and hosting
  operation must be unchanged since Phase A. A first-apply record that only
  held the reservation is removed; otherwise only the field goes, so saved
  ports stay claimed. `host stack up` frees a fresh claim only on
  `stack_submission_failed` (job-start refused before acceptance, or never
  launched); a re-apply keeps its earlier ports, hostnames and worktrees.
- **Chosen: `persist()` writes `hosts.json` only when it changed.** `compose`
  records the loaded legacy document; `persist` skips `write_legacy` when the
  document it would write is identical, and moves its snapshots forward
  after each write. A missing document is still created on first save.
- **Rejected: keep `state.lock` across the whole apply.** One 10-minute
  build stalls every destroy, recover and login-url writer on the controller.
- **Rejected: drop the global lock and rely on target locks alone.** Port and
  hostname allocation would race across targets on one machine.
- **Rejected: write the reserved port into `loopback_port` in Phase A.**
  Reallocation, alias and recovery code read `loopback_port` as delivered
  authority; a pending claim must not look like one.
- **Rejected: free the claim on any failure before Compose.** Source push,
  coverage binds and admission writes happen earlier; only the narrow proofs
  above show that nothing reached the target.

## Invariants / Traps

- Phase B code must change only its own record. Code that changes a top-level
  key or another target during an apply must take the global lock itself and
  write from a fresh read.
- Never pass the Phase A `state` dict to `RecoveryRepository._write` after
  Phase A; use the scoped repository. Writing it back whole is the lost
  update this record exists to prevent.
- Same-target writers that take only `state.lock` (`retire_delivery`) can now
  land during Phase B. The generation check turns that into a failed apply,
  not a clobbered record; do not "fix" it by skipping the check.
- An interrupted apply (`KeyboardInterrupt`, kill, lost SSH) never runs the
  release path: the pending reservation stays and keeps its port and names
  from other targets until the same target applies again or is destroyed.
- `host destroy` keeps a DNS row whose name another target's pending
  reservation holds: that apply may be adopting the row without the global
  lock.
- A `reservation_view` is for checks and allocation only; its synthetic
  `<key>#reserved` rows must never be written.
- Tests: `tests/test_hosting_state_lock_reservation.py`,
  `tests/test_pre_effect_claim_release.py`.

## Pointers

- Code: `sandbox/commands/hosting.py:cmd_host` (apply block),
  `sandbox/commands/hosting.py:_assert_host_apply_names`,
  `sandbox/commands/hosting.py:_host_apply_release_proof`,
  `sandbox/hosting/recovery/repository.py:RecoveryRepository.commit_target`,
  `sandbox/hosting/recovery/repository.py:RecoveryRepository.finish_reservation`,
  `sandbox/hosting/recovery/repository.py:reservation_release_allowed`,
  `sandbox/hosting/state_partition/layout.py:persist`,
  `sandbox/hosting/destroy.py:execute`,
  `sandbox/commands/host_stack.py:_release_refused_submission`
- Tests: `tests/test_hosting_state_lock_reservation.py`,
  `tests/test_pre_effect_claim_release.py`, `tests/test_host_stack.py`
- Related: `docs/plans/2026-12-06-sandbox-turn-efficiency-master-plan.md`
  (Tasks 3.1, 3.2, 4.3), `specs/054-recoverable-delivery-outcomes/`,
  `specs/060-per-target-hosting-operations/`, `specs/071-host-stack-templates/`
  (read-only archive)

## Decision Log

- 2026-12-06: Proposed. Reserve-then-release for `host apply`, target-scoped
  checkpoints, change-only `hosts.json` writes, pre-effect-only claim release.
