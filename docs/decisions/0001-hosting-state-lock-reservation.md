---
id: 0001
title: Host apply reserves under a brief global lock and runs effects under the target lock only
status: accepted
updated: 2026-12-27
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
- when a failed apply or a refused stack submission may free its claims;
- the one lock order that apply and `RecoveryService` share, and the
  per-zone Cloudflare SSL mode lock.

Not covered: the per-remote registration lock (`registered_remote_lock`)
itself, which still spans the whole apply so a re-registration cannot
repoint a remote mid-delivery; image activation lock shapes, which are
unchanged; converting remaining remotes to spec 060 per-target files
(`sb host convert-state` stays the operator step).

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
- Mixed-revision controllers on one `$SANDBOX_HOME` are not safe together.
  A pre-0001 controller allocates ports and checks hostnames without reading
  `apply_reservation`, so it can take a port or name a new controller holds
  only in Phase B. It also restores a zone's SSL mode without the zone lock,
  and its recovery takes `state.lock` before the registration lock (the
  inverted order, which ends in `operation_busy` timeouts, not a hang). Run
  one controller revision per controller home while any apply is in flight.
- A Cloudflare zone's SSL mode is one setting shared by every target in the
  zone. One target's rollback can break another target that saw `strict`.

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
- **Chosen: one lock order.** Target lock (`effect_lock`), then the
  registration lock (`registered_remote_lock`, recovery's authority guard),
  then the binding broker lock, then the zone SSL lock, then `state.lock`.
  `state.lock` is always innermost and brief: no code holds it while taking
  any of the others. `RecoveryService.recover` reads under a brief state lock
  to decide whether authority is needed, releases it, takes the authority and
  broker guards, and then re-reads and re-checks under `state.lock` (a
  hosting operation that changed in between is `generation_conflict`).
- **Chosen: a per-zone SSL mode lock.** `RecoveryRepository.zone_ssl_lock`
  (`runtime/hosting/locks/zone-ssl-<sha256 of zone id>.lock`) covers an
  apply's read, decision and switch to `strict`
  (`hosting._ensure_zone_strict`), and its rollback's restore
  (`hosting._restore_zone_ssl_modes`). Under that lock the rollback reads
  `zone_dependents`: any other target with a saved hostname, saved DNS row
  or held reservation in the zone keeps it `strict`. Unreadable state also
  keeps it `strict`.
- **Chosen: a retry carries an unresolved predecessor's reservation.**
  A pending reservation already on the record belongs to an apply with an
  unknown outcome (killed, crashed). Phase A copies it into the new
  reservation's `superseded` list (oldest first, at most 16, else
  `reservation_chain_full`). Ports and names in that list stay held in
  `reservation_view`, `in_flight_hostname_owner`, `reserved_hostnames`
  (destroy) and `host stack up`. Releasing the retry's reservation on
  pre-effect proof puts the latest predecessor back (`finish_reservation`
  returns `restored`); only a successful apply of the target, or its
  destroy, drops the chain.
- **Chosen: `host stack up` uses the same views as `host apply`.** Ports
  come from every remote name's saved and held reservations (aliases may be
  one machine; no machine proof is read here). Hostnames are checked against
  `reservation_view` and `in_flight_hostname_owner` before the remote claim.
- **Chosen: release only on authoritative pre-effect proof.** A failed apply
  frees its reservation when admission never started (`refused`), or when a
  delivery attempt exists that holds no reservation and recorded no effect
  (`not_accepted`, `effects_started: False`); in both cases the reservation
  must still be this exact one and the record's generation and hosting
  operation must be unchanged since Phase A. A first-apply record that only
  held the reservation is removed; otherwise only the field goes, so saved
  ports stay claimed. `host stack up` frees a fresh claim only on
  `stack_submission_failed`: job-start refused before acceptance (a payload
  with `status: refused` and `ok: false`; any other mix is unknown), or never
  launched. The remote owner-store claim is rolled back first (a fresh claim
  released, a re-apply's claim restored to its earlier ports, names and
  ref); local worktree, manifest and record go only after that succeeds.
  If the remote rollback fails, the record keeps this run's ports, names and
  worktree with `last_apply.claim_rollback: failed`, matching the remote.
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
  lock. Only the final locked read decides this, over the full candidate
  list: a row whose reservation was released since the first read is
  removed, and a kept row reports `reserved_by`.
- Never take the registration, broker or zone SSL lock while `state.lock`
  is held; take `state.lock` last and release it before any remote or
  provider call that waits on another lock.
- A failed apply that switched a zone to `strict` may leave it `strict`
  (`rollback kept zone ... strict`). That is the intended safe side.
- `host status --json` reports a pending reservation as `apply_reservation`
  (operation id, port, hostnames, `superseded` count, `held_ports`); text
  output prints one `apply reservation:` line. Absent means none is held.
- Joined remotes: `host stack list` rows read straight from the lifetime
  store carry `commit_source: "claim"` and `last_apply_source:
  "unavailable_joined"`; their `commit` is claim-time, not delivered.
- A `reservation_view` is for checks and allocation only; its synthetic
  `<key>#reserved` rows must never be written.
- Tests: `tests/test_hosting_state_lock_reservation.py`,
  `tests/test_pre_effect_claim_release.py`.

## Pointers

- Code: `sandbox/commands/hosting.py:cmd_host` (apply block),
  `sandbox/commands/hosting.py:_assert_host_apply_names`,
  `sandbox/commands/hosting.py:_host_apply_release_proof`,
  `sandbox/commands/hosting.py:_ensure_zone_strict`,
  `sandbox/commands/hosting.py:_restore_zone_ssl_modes`,
  `sandbox/hosting/recovery/repository.py:RecoveryRepository.zone_ssl_lock`,
  `sandbox/hosting/recovery/repository.py:new_reservation`,
  `sandbox/hosting/recovery/repository.py:released_reservation`,
  `sandbox/hosting/recovery/service.py:RecoveryService.recover`,
  `sandbox/hosting/recovery/repository.py:RecoveryRepository.commit_target`,
  `sandbox/hosting/recovery/repository.py:RecoveryRepository.finish_reservation`,
  `sandbox/hosting/recovery/repository.py:reservation_release_allowed`,
  `sandbox/hosting/state_partition/layout.py:persist`,
  `sandbox/hosting/destroy.py:execute`,
  `sandbox/commands/host_stack.py:_release_refused_submission`,
  `sandbox/commands/host_stack.py:_reserved_loopback_ports`
- Tests: `tests/test_hosting_state_lock_reservation.py`,
  `tests/test_pre_effect_claim_release.py`, `tests/test_host_stack.py`
- Related: `docs/plans/2026-12-06-sandbox-turn-efficiency-master-plan.md`
  (Tasks 3.1, 3.2, 4.3), `specs/054-recoverable-delivery-outcomes/`,
  `specs/060-per-target-hosting-operations/`, `specs/071-host-stack-templates/`
  (read-only archive)

## Decision Log

- 2026-12-06: Proposed. Reserve-then-release for `host apply`, target-scoped
  checkpoints, change-only `hosts.json` writes, pre-effect-only claim release.
- 2026-12-06: Review fixes. A retry carries an unresolved predecessor's
  reservation; one lock order with `state.lock` innermost (recovery
  restructured); per-zone SSL mode lock with dependents check on rollback;
  stack up checks ports across remote names and reserved hostnames, rolls
  the remote claim back first and trusts only `ok: false` refusals; destroy
  decides reserved DNS rows under its final lock; mixed-revision hazard,
  `host status` reservation view and joined list provenance documented.
- 2026-12-27: When the host has a reservation but cannot verify a deployment, status and the failed follow point to the evidence an owner needs. The allocator still refuses the port.
