# Archived: paused Tailnet URL sharing (checkpoint branch)

Status: archived 2026-12-07. Nothing here is scheduled. Read this before
restarting Tailnet URL sharing.

## Source

- Branch: `origin/checkpoint/stack-page-access-20261113`
- Tip: `dc798ef9ca4f65e5e9f810de7be02d27cf643686` (2026-11-13,
  "chore: checkpoint preserved stack access work before reconciliation")
- No other branch or remote ref contains this tip. 20 commits are reachable
  only through this branch.

To restore any file: `git show dc798ef9ca4f65e5e9f810de7be02d27cf643686:<path>`.
That works only while the branch, or a ref to the SHA, still exists.

## Files that exist only on this branch

Code and tests (absent from `latest` at `ab9d11dce`):

| Path | Lines | What it holds |
| --- | ---: | --- |
| `sandbox/hosting/share/tailnet_actor.py` | 202 | Owner-side adapter that turns a live ControlGate `AuthenticatedControlReceipt` into a sealed `ValidatedShareActor` lease. Binds the gate policy epoch, a trusted `OwnerDelegationPolicy` (revision and digest) and the installation `ReceiverBinding`. `admit_share_actor` / `revalidate_share_actor` refuse on policy drift, receiver-binding change, forged or serialized contexts, and calls from an event loop. Async wrappers run the checks in a worker. |
| `sandbox/hosting/share/tailnet_target.py` | 251 | URL selector parsing (`parse_url`: http/https, MagicDNS or tailnet IPv4/IPv6 literal, explicit port, private query kept out of `repr`, 4096-byte cap) and `bind_node`, which binds a selection to one observed node only when DNS name and the full address set match. Types: `URLSelection`, `ReceiverSnapshot`, `NodeSnapshot`, `AddressBinding`. |
| `tests/test_share_tailnet_actor.py` | 134 | 8 tests: genuine receipt binding, forged receipts, gate restart and member disable, policy and receiver drift, no serialization, worker-only sync API, fail-closed policy loading. |
| `tests/test_share_tailnet_target.py` | 125 | 10 tests: accepted URL forms, IP selector is not authority, IPv6 brackets, query secrecy, immutability, rejected forms, overlong UTF-8, node and address binding. |

Design docs, also only on this branch (spec number 090 was later reused on
`latest` for `090-keep-set-cleanup`):

- `specs/090-unified-tailnet-sharing/` (9 files: `spec.md`, `prd.md`, `plan.md`,
  `research.md`, `data-model.md`, `quickstart.md`, `tasks.md`,
  `contracts/sharing.md`, `checklists/requirements.md`). Added in `f6bec6b99`,
  refined in `c8260b98d`, `8901007dc`, `9bbb139a1`, `ac02ed615`.

## Completed versus paused

Written, with tests, on the branch:

- Target types, URL parsing and node/address binding (090 tasks T003 to T005).
- Actor adapter over the real authentication receipt (T006, T007).

Paused, never written:

- Receiver observer: `tailnet_observer.py` and its tests (T008, T009). Nothing
  produces the trusted `ReceiverSnapshot` / `NodeSnapshot` values that
  `bind_node` expects.
- Transport: `tailnet_transport.py` and its tests (T013, T014), the
  `host share` URL input path (T011, T018), and gate-factory wiring in
  `login_service/runtime.py` (T019).
- The 090 `tasks.md` has every box unchecked, including T001/T002 (policy
  reconciliation and dependency ownership).

## Why it does not restore as-is

`tailnet_actor.py` and its test import `sandbox.hosting.shared_credentials`
(spec 086) and `sandbox.installation` (spec 089). Neither package is on
`latest`. Their source survives on `origin/feat/shared-server-secret-use`
(`8ae8fce07`) and `origin/plan/shared-server-installation` (`7a96cd8e6`), not
on this branch alone. `tailnet_target.py` only needs `sandbox.hosting.share`,
whose names it imports (`ShareRefusal`, `validate_scope`, the TTL and use
limits) all still exist on `latest`.

## Spec 088 is on `latest`

The stack page and one-link access work this branch checkpointed landed as
`9cc1065e5` ("feat: stack page and one-link access (spec 088)"), which is on
`origin/latest` and in `ab9d11dce`. `specs/088-stack-page-access/` is on
`latest`. Every function, class and exported symbol in the checkpoint commit's
Python and TypeScript files exists on `latest`, except two that `latest`
later replaced on purpose: `_inspect` in `owner_panel_gate.py` (removed in
`de987c8af`) and `findStack` in `src/web/src/pages/stack.ts` (replaced by
`findShared` in `edf741a1e`).

With this note in place, `origin/checkpoint/stack-page-access-20261113` can be
deleted. Deleting it drops the four files and the 090 design docs above from
every branch. Their content stays recoverable by SHA until Git garbage
collection.

## Same-wave salvage audit (2026-12-07)

Four dirty worktrees were compared with `ab9d11dce` in the same pass:

| Worktree | Dirty content | Outcome |
| --- | --- | --- |
| `~/.t3/worktrees/sandbox/staging-tailnet-only-re-095f366f010d4519` | `server_cli_exec_recovery.py` drops the group/other-writable check on the lease directory; a matching doc paragraph | Not salvaged. It weakens a security control, and `latest` went the other way in `b947aa6c1` ("private lease directory too"). |
| `.scratch/sandbox/side-by-side-install/fable2-before` | untracked `tests/test_preview_destroy_failures.py` | Not salvaged. The copy on `latest` is a strict superset (adds the timed-out row and Cloudflare-failure cases, `a392b8ac4`). |
| `.scratch/sandbox/tailnet-docs-20261112` | untracked `docs/plans/remote-recreate-and-workspace-cleanup.md` | Not salvaged. Its own status line says the user cancelled it. |
| `.worktrees/sandbox-edge-hold-isolated-home` | 15 files: explicit `SANDBOX_HOME` state isolation, plus a clean-URL `disabled` guard | Partly salvaged: the `disabled` early return in `_secure_at_create`, its two tests and one doc sentence. The `SANDBOX_HOME` isolation was not: it moves focus and active-project markers, turns off auto-migration and the `.env` writer for any shell that exports `SANDBOX_HOME`, and needs an owner decision. A full copy is kept at `.scratch/sandbox/wip-snapshots-20261207/small-edge-hold/` (`tracked.patch` plus `untracked/tests/test_explicit_home_state_isolation.py`). |
