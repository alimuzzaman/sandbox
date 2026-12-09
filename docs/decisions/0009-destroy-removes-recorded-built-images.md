---
id: 0009
title: Destroy removes a named image only when the target's own build or verified delivery recorded its exact id
status: proposed
updated: 2026-12-09
paths:
  - sandbox/hosting/destroy.py
  - sandbox/commands/hosting.py
  - sandbox/hosting/lifetime/reaper.py
  - tests/test_destroy_recorded_images.py
---

# 0009: Destroy removes a named image only when the target's own build or verified delivery recorded its exact id

## Scope & Non-Goals

A hosted stack can tag its built images with an explicit `image:` next to
`build:` (`xspeed-hub-sandbox/hub:pr-hub-710`). Since e8f710182 (2026-12-04),
`host destroy`, `host stack down` and the host-side reaper keep every such tag:
the Compose project label on an image cannot prove which target owns a tag,
because a build-cache hit gives two targets the same image id, and the id
carries the first builder's label. Every removed PR stack therefore left its
images on the host, with no Sandbox path to remove them (xspeed-dev,
2026-12-09: 19 tags of 9 removed stacks).

This record covers images a target built itself (including images built locally
and delivered via `--local-images`). Owned default names
(`<compose project>-<service>`) keep their existing removal. Images pulled
rather than built (including pinned external images in a `--local-images`
receipt) and untagged images are out of scope and stay.

## Hard Constraints

- The label is not proof of ownership (the reason for e8f710182). Proof must
  come from the build itself.
- The reaper runs on the host from the host's own lifetime records, not from
  the controller's `hosts.json`, so the proof must live on the host and be read
  by the shared teardown script (`destroy._remote_teardown_command`).
- Nothing a later apply, another target or a running container depends on may
  be removed. A failure to record or to check must keep the image.

## Decisions & Rejected Alternatives

- **Chosen:** a bounded best-effort step on the host keeps
  `<runtime dir>/built-images` (0600, atomic replace, merged by tag, this run's
  tags first within 64 rows). Before each `compose build` in `_run_compose` it
  claims the tags of the built closure (services with both `build` and `image`)
  as `<tag> pending`; after the build it records `<tag> <image id>`; a
  `compose.build: false` target claims the images its services use as `pending`,
  except a `--local-images` apply which records `<tag> <verified id>` for its
  verified built/shared artifact images after re-checking
  `docker image inspect --format '{{.Id}}'` under `.built-images.lock` (falling
  back to `pending` on mismatch or inspection failure, while pinned external
  images stay `pending`). The
  teardown removes a recorded tag with a non-forced `docker rmi <tag>` only when
  the tag still resolves to the recorded id, no container, running or stopped,
  uses that id, and no other target's `built-images` names the tag or the id.
  Otherwise it keeps it and reports `moved`, `claimed`, `shared`, `refused` or
  `unlisted`. Tags with no record stay `unverified`.
- **Chosen:** the claim writes and destroy's whole check-and-remove step hold
  one host-wide flock, `runtime/hosts/.built-images.lock`. A destroy that holds
  it sees every claim written before; a build that claims after it waits until
  the removal is done and then builds the tag again. No lock is held across a
  build. After 60s a `pending` or `record` write goes ahead without the lock and
  says so (the build that follows recreates the tag), but a `claim` refuses the
  apply: an unlocked claim could land after a running destroy read the records,
  and the no-build preflight could then pass for an image that destroy removes.
- **Rejected:** recording in the controller's `hosts.json`, because the
  reaper never reads it.
- **Rejected:** recording in the lifetime record, because that store is
  shipped verbatim and governed by spec 077; widening it is a larger change
  than the problem needs.
- **Rejected:** going back to "label plus no container uses it" (the rule
  before e8f710182), because a cache hit can make another live target's tag
  look like ours.

## Invariants / Traps

- `--local-images` applies record only verified built/shared artifact image
  references (`artifact is not None`) inside the target's Compose service
  closure, and re-check the live `docker image inspect` ID equals the receipt's
  verified ID under `.built-images.lock` (matching `.Id` on both classic
  `config_digest` and containerd `manifest_digest` remotes). Pinned images and
  plain `compose.build: false` applies remain `pending` claims.
- The record is read only from a regular file (not a symlink) inside the
  target's own runtime dir, and only lines matching the safe-reference and
  `sha256:<64 hex>` patterns count.
- The record step always exits 0 and never fails an apply, except a `claim`
  that could not take the lock. A tag it could not
  inspect is dropped from the record, so destroy keeps it as unproven.
- Recorded tags are removed after this target's containers, before the
  runtime dir (and the record with it) is removed. A retry after the runtime
  dir is gone keeps the remaining tags, which is safe.
- A failed container listing (three tries), a lock not taken within 60s, and
  any other target's record that cannot be read or is not a regular file keep
  every recorded tag as `unlisted`; never read them as "no users" or "no claim".
- The claim check matches another record's tag alone (any id text, including
  `pending`), so a pending claim protects a tag. A stale claim keeps a tag
  forever; that leaks, but never removes something in use.
- A recorded tag must match `^[A-Za-z0-9][A-Za-z0-9._/:@-]*$`, so it is never
  read as a docker option. `docker.io/`, `index.docker.io/` and a `library/`
  prefix on a single-component name are stripped, so every Docker Hub spelling
  of a tag is recorded as `docker images` prints it.
- Tags without a record keep the e8f710182 behaviour: reported, never removed.
- A `compose.build: false` target claims before its preflight, and `pending`
  claims every image in the closure, built or not, so no tag a target is about
  to start can be removed after its claim. A target with no claim (a failed
  claim write, or one applied by an older controller, which spec 061 allows)
  still has a narrow window between its build and its `up` in which another
  target's destroy may remove a tag with the same name and id.
- The lock and the claim index cover one `$SANDBOX_HOME`. Two Sandbox homes
  (two SSH users or two registrations with different homes) on one Docker
  daemon do not see each other's claims, so a destroy in one home can remove a
  tag a `build: false` target in the other home claimed but has not started.
  Sandbox assumes one home per Docker daemon on a remote.
- A `pending` claim that outlives its target (a dropped record step, a runtime
  dir kept by mistake) keeps the tag forever; nothing will remove it. That is
  the accepted cost of failing closed.
- The reaper lists recorded tags (`recorded_image`) as `named_image` intents
  before it removes anything, since a recorded tag may carry another project's
  label and is then missing from the label listing.
- Tests: `tests/test_destroy_recorded_images.py` (real shell with a fake
  `docker`), `tests/test_hosting_destroy.py`
  (`test_dry_run_prints_kept_before_the_dry_run_line`,
  `test_confirmed_destroy_prints_kept_after_removed`), `tests/test_hosting.py`
  (`test_default_compose_apply_requests_a_fresh_build`).

## Pointers

- Code: `sandbox/commands/hosting.py:_built_images_record_command`,
  `_record_built_images`; `sandbox/hosting/destroy.py:_recorded_images_shell`,
  `_recorded_probe_shell`, `_named_images_shell`
- The reaper (`sandbox/hosting/lifetime/reaper.py`) and an owner apply run
  this code on the host, so they get it only after `sb remote service migrate`.
  Stacks applied before that have no record, and their tags stay.
- Related: `docs/decisions/0008-destroy-retry-after-finished-teardown.md`,
  `docs/remote-hosting.md` (host destroy)

## Decision Log

- 2026-12-09: Proposed. Record built image ids per target and remove only proven ones.
- 2026-12-09: Review: fail closed on unreadable records, pending claims before a build,
  claims for `build: false` targets, one host-wide lock, `unlisted` reason.
- 2026-12-09: Re-check: a `claim` refuses instead of writing without the lock; Docker Hub
  spellings normalized; one home per Docker daemon stated; owned default names skipped in
  the dry-run probe.
- 2026-12-09: Extend `mode="claim"` to record `<tag> <verified id>` for verified
  `--local-images` built/shared artifacts after re-inspecting `.Id` under `.built-images.lock`
  so `host destroy` and the reaper remove them safely.
- 2026-12-09: Office Opus 5.5 review (no blocking findings); malformed delivered-image payloads fall back to pending claims instead of exiting before claim write.
