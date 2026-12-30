---
id: 0032
title: A host apply that fails before the deployed files change closes its own delivery
status: accepted
updated: 2026-12-30
paths:
  - sandbox/commands/hosting.py
  - sandbox/hosting/server_cli_target.py
  - sandbox/delivery/service.py
  - tests/test_hosting_retirement.py
  - tests/test_share_private_rollout.py
  - tests/test_source_push_limit.py
  - tests/test_host_server_owner.py
---

# 0032: A host apply that fails before the deployed files change closes its own delivery

## Scope & Non-Goals

Extends 0029 from the preflight to the source stage of `sb host apply`: the
disk check, the rollback reserve, the source folder and the source upload. A
timed-out upload used to leave the delivery `unknown`, and the next apply was
refused until someone ran `sb host retire-delivery`.

It does not change admission, the predecessor check, `sb deploy`,
`sb host preview`, the control protocol or the stored record format. A job that
is killed during the upload is not covered.

## Hard Constraints

- A record closes only on proof. Everything else stays `unknown` and keeps the
  fence of 0029.
- Older code reads the same records and refuses unknown fields, effect states
  and reason codes. So the closed record uses only what exists: state `failed`,
  stage `source`, effect state `removed`.
- An upload that timed out can still finish on the server.
- A private target answers 404 before any source is sent (spec 081). A public
  name whose owner asked for a private site never becomes public again.

## Decisions & Rejected Alternatives

What an apply does on the server, in order, up to the first change to the site:

| Step | Effect | On failure |
|---|---|---|
| Target lease | lease file, before admission | released by the apply |
| Front-door, wildcard and DNS checks | none, they read | 0029 |
| Shared zone claim | claim in the zone store | `unknown` |
| Deny route of a private target (`edge_apply`) | public names answer 404 | undone, see below |
| Disk check and rollback reserve | one 32 MiB file outside the site | file removed |
| Source folder | folder and empty Git repository, if missing | kept |
| Source upload (`source_publish`) | Git objects and one ref | kept |
| Reset of the checkout | **files that the containers mount** | `unknown` |

- **Chosen:** the upload does not count as a change to the site. Both push paths
  run `git receive-pack` with `receive.denyCurrentBranch=ignore`, so the server
  receives objects and one ref, never a file of the checkout. The checkout
  changes only in `remote.update_target_to`, by commit ID.
- **Chosen:** an upload that finishes late does not disturb the next apply. That
  apply resets to its own commit ID, retries while the ref is locked, and Git
  moves a ref only from the value the push had read. If the branch was rewritten
  in between, the next push reports `remote_branch_diverged`, as after any
  completed push, and that failure closes its own record too.
- **Chosen:** the server-local push of a joined server now passes the same
  `receive-pack` option. Before, the repository's `updateInstead` setting
  let it rewrite the checked-out files when the pushed branch was checked out.
- **Chosen:** any failure between the `source_publish` checkpoint and the reset
  first undoes what this apply added, under the same target lease. The route
  goes first, then the reserve. The record closes as `failed`, stage `source`,
  when all of these hold:
  1. The `source_publish` checkpoint was written.
  2. The target is public, or its front door is again byte for byte what it was.
  3. No shared zone was claimed and no reply of the server owner's own child was
     lost (as in 0029).
- **Chosen:** the deny route is undone only when the installed route is still
  exactly the one this apply wrote. A marked private route goes back. A name
  that had no route has none again. The `edge_apply` effect is then `removed`.
- **Chosen:** a name that was public stays closed, and the record stays
  `unknown`: the site did change.
- **Chosen:** a reserve that could not be removed does not keep the fence. It is
  no part of the site, and the next apply writes the same path. The error names
  it and keeps the code of the original failure.
- **Chosen:** the `source_publish` effect stays `unknown` in the closed record,
  because the upload may still arrive.
- **Chosen:** a refused source replay undoes the route and the reserve, but its
  record stays `unknown`. `retire-delivery` clears the unproven revision that
  caused the refusal, and it refuses a closed record.
- **Rejected:** looking on the server for the uploaded commit after a timeout.
  The answer does not matter for the site, and the server is often unreachable.
- **Rejected:** closing the record of a killed job from its job state. The reset
  runs before the next checkpoint, so the record cannot tell an upload from a
  reset.
- **Rejected:** a new reason code or effect state. Older readers refuse it.

## Invariants / Traps

- A new step between the `source_publish` checkpoint and `update_target_to` must
  not change a file, container, route or DNS record of the site. If it does,
  undo it in `_undo_before_reset` and prove the result, or move it after the
  reset.
- Never drop `receive.denyCurrentBranch=ignore` from a hosted push. Without it a
  failed push can have changed the files of a running site.
- `site_unchanged` is the proof. It is set in one place, after the undo. Absent
  means `unknown`.
- `owner_effect_unknown` is checked before the undo: a lost child may still run,
  so nothing is undone and the lease stays. It is checked again after the undo,
  which can lose a reply too.
- An exception outside `_HOST_APPLY_FAILURES` is undone, but keeps its own type
  and leaves the record open (0029). A failed cleanup is its cause, never a
  `HostingError` around it.
- The route is restored before the reserve is removed, because the job may end
  in between.
- A reserve whose creation itself timed out can stay on the server until the
  next apply of the target.

## Pointers

- Code: `sandbox/commands/hosting.py:_apply_host_unleased`,
  `_undo_before_reset`, `_reopen_route_before_reset`, `_failed_before_reset`,
  `_close_failed_delivery`;
  `sandbox/hosting/server_cli_target.py:OwnerHostTarget.push_commits`;
  `sandbox/delivery/service.py:_failed_before_site_change`
- Tests: `tests/test_hosting_retirement.py` (`PreEffectFailure`),
  `tests/test_share_private_rollout.py` (`FailedPrivateApplyTests`),
  `tests/test_source_push_limit.py`, `tests/test_host_server_owner.py`
- Related: `docs/decisions/0029-close-apply-refused-before-effects.md`,
  `docs/delivery-outcomes.md`

## Decision Log

- 2026-12-30: Proposed. A source upload that timed out left the target fenced
  although nothing on the site had changed.
- 2026-12-30: Accepted after two review rounds. An exception outside the named
  failures keeps the record open, also when the cleanup fails.
