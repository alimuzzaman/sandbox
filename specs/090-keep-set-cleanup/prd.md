# Product Requirements Draft: Keep-set-first host cleanup routine

**Status**: Ready

**Created**: 2026-12-03

**Last Refined**: 2026-12-03

**Input**: "Proper cleanup process that cleans everything except what is needed. 22 hosted stacks and Miu do not need 252.8 GB on xspeed-dev. Find the leak, put every finding into the cleanup routine so no manual investigation is needed next time."

**Drafting Configuration**: Claude Opus 5.5 (root, medium effort); Gemini 4 Hydrogen for read-only code survey

**Final Validation**: `PASS` — independent read-only review, Codex Office GPT-6.2 Sol (8 rounds)

**Validated On**: 2026-12-03

**Artifact Owner**: `speckit-refine`

**Next Stage**: `speckit-specify`

> This document captures product intent before formal specification. It must
> not contain implementation plans, task breakdowns, contracts, or source-code
> changes.

## Problem and Motivation

xspeed-dev (317 GB disk) sits at 90-95% used. Its live workload is 22
registered hosted stacks, two workspace stacks run from Sandbox releases, one
PR review stack, Infisical, and Miu. A read-only measurement on 2026-12-03
(271.8 GB used) found:

| Observation | Size (GB, 10^9 bytes) | Why the daily routine keeps it |
|---|---|---|
| `deploy-src` total, of which `hosts/` (hosted stack sources) is 4.4 and one other checkout backs a running PR stack | 94.7 | Name-glob exclusions shield whole families; entries not measured inside the time budget are skipped; 7-day idle window |
| Docker build cache, of which Docker calls 17.1 reclaimable | 28.1 | No cap; not part of the routine |
| Docker volumes attached to no container: 1,844 of 1,925, 1,862 carrying no compose label | 21.2 | Only workspace package volumes are recognised |
| `/tmp` | 8.5 | Monitoring only |
| Image tags no container uses (unique layers) | ~7 | Images without a Sandbox compose label are ignored |
| Other directories in the Sandbox user's home | ~10.7 | No owner, never reported |
| Unexplained: filesystem used minus everything measured | ~39 | Never measured (Docker data-root internals, container logs and deleted-but-open files are suspects, unconfirmed) |

How much of this is safely removable, and the true working set, are not yet
established; a reviewed baseline (below) establishes them. Each investigation
so far was manual and repeated, and the host refilled in between. The current
model deletes only what it can prove is garbage within a budget and keeps
anything unrecognised forever. The owner wants the opposite: keep only what is
needed.

## Users and Desired Outcomes

- **Host owner**: the host stays near its real working size without manual
  investigation; one report per run says what was kept and why, what was
  removed, and what space is still unexplained.
- **Workloads on the host** (hosted stacks, Miu, Infisical, active agent
  work): never lose sources, images, data, recent work or unpushed work to
  cleanup, whether running or stopped.
- **Sandbox maintainers**: every new kind of accumulation appears in the run
  report as attributed or unexplained space, so it becomes product evidence
  instead of a manual investigation.

## Goals

- G1. Decide what to keep from live evidence (a keep-set). Remove only items
  outside the keep-set that Sandbox affirmatively owns.
- G2. Cover the categories that accumulate today: workspace checkouts, Docker
  volumes, Docker build cache, image tags, `/tmp` leftovers, expired runtime
  artifacts.
- G3. Attribute the whole filesystem in each run: per category, kept with
  reasons, removed, unknown ownership, and unexplained, including Docker
  data-root internals, container logs and deleted-but-open files when the host
  permits reading them.
- G4. Replace name-glob exclusions with explicit pins on named items.
- G5. Keep today's safety envelope: plan before apply, apply bound to the
  recorded plan, per-item revalidation, a deletion manifest, truthful outcomes.

## Non-Goals

- Removing anything without affirmative Sandbox ownership: co-tenant
  workloads (Miu, Infisical, others), system packages, `/usr`, `/opt`, `/srv`,
  system logs.
- Automatically removing home-directory leftovers (reported only).
- Retiring stopped containers or idle keepalive stacks in general (reported;
  a separate follow-up). The one exception is existing finished-job
  retirement (Scenario 10b).
- Changing the remote control protocol or job service.
- Changing how test generators create volumes or image tags (follow-up).

## Ownership

An item is **Sandbox-owned** when any of these holds:

- it lives under a Sandbox-managed root (deployment sources, runtime, job
  artifacts, download cache);
- it is a Docker object labelled with a Sandbox compose project, or created by
  a Sandbox build;
- the host owner has declared the host **Sandbox-dedicated**, and the item is
  an unlabelled anonymous Docker volume, a dangling image, build cache, or a
  `/tmp` item of the Sandbox user, and it matches no co-tenant declaration.

Everything else is **unknown ownership**: reported with its size and never
removed. If the co-tenant declarations are missing or unreadable, the
dedicated-host rule grants no ownership in any mode (timer, preview, one-time):
anonymous volumes, dangling images, build cache and `/tmp` items whose
ownership rests only on that rule are then kept as unknown.

Co-tenants (Miu, Infisical, and any other) are declared per host as
paths, Docker labels, name patterns and image repositories; their items are
always kept. xspeed-dev is declared Sandbox-dedicated (owner decision), with
co-tenant declarations for Miu and Infisical taken from their operators before
the first destructive run.

## Product Scenarios

### Scenario 1 — Daily run on a full host

- **Starting state**: hosted stacks running, many idle checkouts, many orphan
  volumes, a large build cache.
- **User action**: the daily timer fires.
- **Expected outcome**: the timer plans, then applies its own recorded plan:
  every Sandbox-owned item outside the keep-set and idle longer than the window
  is removed; the build cache is reduced toward its cap; the run report shows
  space by category, kept items by reason, unknown ownership, and unexplained
  space.

### Scenario 2 — Stopped or containerless registered hosted site

- **Starting state**: a registered hosted site is stopped, or its containers
  were removed.
- **Expected outcome**: its source, the images its configuration names, and
  its data volumes are kept; it can start again afterwards with its data.

### Scenario 3 — Recent, unpushed, or unverifiable work

- **Starting state**: a checkout was touched 3 hours ago, has uncommitted or
  unpushed changes, or its last use or push state cannot be determined.
- **Expected outcome**: kept, reported as recent, unpushed, or unverifiable.
  The one exception to "recent" is a finished-job workspace (Scenario 10b),
  whose own recent modification time does not keep it.

### Scenario 4 — Pinned item

- **Expected outcome**: kept as pinned until unpinned.

### Scenario 5 — Missing safety evidence

- **Starting state**: Docker is unreachable, or the hosted-site registry, job
  ledger, lease records or workspace ownership cannot be read.
- **Expected outcome**: the keep-set pass removes nothing and reports which
  safety evidence was missing. The existing expired-hosted-target pass keeps
  its own established safety rules and is reported separately.

### Scenario 6 — Optional measurement missing

- **Starting state**: the Docker data root cannot be read without privilege,
  or an item's size could not be measured in time.
- **Expected outcome**: cleanup proceeds. The unreadable space is reported as
  unexplained with the reason; an unmeasured removable item may still be
  removed, its size reported as unmeasured, and freed space reported from the
  filesystem before and after.

### Scenario 7 — Item changes between plan and apply

- **Starting state**: after planning, a planned volume is attached, a planned
  checkout is touched or opened, or an item is replaced by a new one with the
  same name.
- **Expected outcome**: that item is skipped as changed; the rest proceed.

### Scenario 8 — Safety evidence lost during apply

- **Starting state**: Docker or the registry becomes unreadable mid-apply.
- **Expected outcome**: the run stops removing, reports partial with the
  reason, and never treats missing evidence as a removal failure.

### Scenario 9 — Co-tenant and unknown items

- **Starting state**: an unattached named volume belongs to another workload;
  a same-user `/tmp` directory holds Miu data.
- **Expected outcome**: both kept: the volume reported as unknown ownership,
  the directory as co-tenant.

### Scenario 10 — Build cache cap

- **Starting state**: 28 GB of build cache, all of it used within the last 24
  hours, some of it by a build running now.
- **Expected outcome**: the idle window does not apply to cache. The cap
  applies to eligible cache (Sandbox-owned, not held by a running build, not
  pinned, not co-tenant); eligible cache is trimmed least recently used first
  until total cache is at most 10 GB or no eligible cache remains. The report
  shows total cache, protected cache by reason, and any excess over the cap.

### Scenario 10c — Cache above cap with declarations unavailable

- **Starting state**: 28 GB of cache on a dedicated host whose co-tenant
  declarations cannot be read.
- **Expected outcome**: cache whose Sandbox ownership rests only on the
  dedicated-host rule is kept as unknown ownership; the report shows the
  excess over the cap and that reason.

### Scenario 10a — Declarations unavailable

- **Starting state**: the timer runs on a dedicated host whose co-tenant
  declarations cannot be read.
- **Expected outcome**: an unlabelled anonymous volume and a same-user `/tmp`
  directory are kept and reported as unknown ownership; Sandbox-labelled and
  Sandbox-root items are still handled normally.

### Scenario 10b — Finished-job workspace with containers

- **Starting state**: a Sandbox workspace whose every job finished more than
  the finished-job idle threshold ago still has an idle keepalive or stopped
  containers of its own stack, its directory was modified within the idle
  window (by its own job), and it has no other keep reason: no lease, pin,
  unpushed or unverifiable work, or process using it.
- **Expected outcome**: retired together with its own stack's containers.
  Finished-job evidence outranks the directory's own recent modification time
  (the job itself touched it), as in current policy. Retirement waives only the workspace's own container reference; a
  workspace whose containers belong to another project, or that has any other
  keep reason (pin, lease, unpushed or unverifiable work, open by a process,
  a job not yet finished long enough), is kept. This tightens current
  policy, which does not check pins, unpushed work or open files here.

### Scenario 11 — One-time cleanup on xspeed-dev

- **Starting state**: the owner has the reviewed baseline.
- **User action**: the owner approves an exact item list.
- **Expected outcome**: approval only narrows the eligible list; it never
  overrides a rule. Each approved item must still pass the same ownership,
  keep-set, age and revalidation rules (with their defined exceptions) at
  apply time. The one-time operation removes only approved item identities
  and runs no other deletion pass. A workspace and its own stack's containers
  are listed as separate identities; a workspace whose containers are not all
  approved is skipped as incompletely approved, never removed without them. An approved item that changed or
  was replaced under the same name is skipped, and loss of safety evidence
  mid-apply stops the operation as partial. Any item added later needs fresh
  approval.

### Scenario 12 — Preview

- **User action**: the owner previews the routine.
- **Expected outcome**: the same plan and attribution, nothing removed.

## Proposed Product Behavior

- **One keep-set for every general pass**: the existing safe-tier pass and the
  new pass both honor the same keep-set, ownership and missing-evidence rules.
  Only the expired-hosted-target reaper keeps its own lifecycle policy.
- **Keep-set** (kept regardless of age): anything any container uses, running
  or stopped, except finished-job workspaces as defined in Scenario 10b; registered hosted sites with their sources, configured images
  and data volumes, until the site is unregistered or its existing expiry
  reaps it; active jobs, leases and reservations; items open by a process or
  containing a process's working directory; items touched within the idle
  window (except finished-job workspaces, Scenario 10b); checkouts with uncommitted, unpushed or unverifiable work; pinned
  items; declared co-tenant items; Sandbox's installation, releases in use and
  runtime state.
- **Removable**: Sandbox-owned items in the covered categories outside the
  keep-set and idle longer than the window, plus finished-job workspaces
  (Scenario 10b) regardless of their directory's age. The build cache is exempt from the
  idle window; eligibility and the stopping rule are as in Scenario 10.
  Protected cache counts toward the 10 GB total and can leave the host above
  the cap.
- In the daily routine only, the expired-hosted-target pass runs first, as
  today. The one-time operation never runs it.
- Defaults: idle window 24 hours, build cache cap 10 GB; both configurable per
  host.
- **Glob retirement**: name-glob exclusions no longer protect anything in any
  pass. For the first 7 runs after the change, each report lists the space
  each former glob would have kept, so the owner can pin what still matters;
  the globs are then dropped from the report.
- Each run report reconciles: filesystem used = attributed by category +
  unknown ownership + unexplained, counting shared image layers once; and
  shows net filesystem change separately from space attributed to removals.

## Constraints and Dependencies

- Runs on the host as the Sandbox user through the existing routine timer.
- Privileged reads are used only when already permitted without a prompt and
  are never required for cleanup.
- Must coexist with the hosted-target reaper and wildcard renewal passes.
- Existing command outputs stay backward compatible; new report data is
  additive.

## Decisions

| Decision | Choice | Rationale | Confirmed by |
|----------|--------|-----------|--------------|
| Idle window | 24 hours | Live and recent work is kept by evidence, not age | User 2026-12-03 |
| Build cache | Cap 10 GB, most recently used kept | Keeps test builds warm | User 2026-12-03 |
| Name-glob exclusions | Retired in every pass; replaced by keep-set evidence plus pins; 7 runs of "would have kept" reporting | Globs shielded dead checkouts | User 2026-12-03 |
| Build cache age | Idle window does not apply; LRU trim of eligible cache to cap; ownership, pins and running builds still protect | A cap that waits 24 h never holds | Root, from the user's cap decision |
| Stopped containers and keepalives | Report only, except finished-job retirement as defined in Scenario 10b | No new retirement category | Existing policy (spec 066), tightened |
| Declarations unavailable | Dedicated-host ownership disabled in every mode | Fail closed | Root |
| One-time cleanup | xspeed-dev only, exact approved list, fresh approval for additions | Immediate relief, owner control | User 2026-12-03 |
| Findings | Every investigation finding becomes routine behavior or report data | No manual investigation next time | User 2026-12-03 |
| xspeed-dev ownership | Declared Sandbox-dedicated, with co-tenant declarations for Miu and Infisical | "Clean everything except what is needed" on this host | User 2026-12-03 |
| Unknown ownership | Never removed, always reported with size | Avoids destroying other workloads' data | Root, deny-by-default policy |
| Unmeasured size | Does not block removal when keep-set and ownership checks pass | Size is reporting, not safety | Root, from the measured blocker |
| Unverifiable git or last use | Keep | Fail closed | Root |
| Home leftovers | Report only | Not Sandbox-owned | Root |

## Open Questions

- None blocking the specification. Miu's and Infisical's co-tenant
  declarations are prerequisites for any dedicated-host deletion on
  xspeed-dev, unattended or one-time; until they exist those items stay
  unknown and kept.

## Acceptance Outcomes

Sizes in GB (10^9 bytes), sampled from filesystem capacity at the start and
end of each run.

- AO1. After the one-time cleanup and the first new routine run on xspeed-dev,
  used space is at most 100 GB, or at the level the reviewed baseline shows as
  reachable and the owner confirms; every registered hosted site, Miu and
  Infisical pass their health checks before and after.
- AO2. For 7 consecutive daily runs afterwards, used space at each run's end
  stays within 20 GB of the post-cleanup level without manual cleanup.
- AO3. Each run report accounts for used space as attributed + unknown
  ownership + unexplained, with unexplained at most 10% of used space or
  named with the reason it could not be read; it covers deployment sources,
  Docker images, volumes, build cache, container logs, Docker internals,
  `/tmp`, runtime, and home leftovers.
- AO4. In regression scenarios 2-5, 7-9 and 10a-10c, nothing in the keep-set or of
  unknown ownership is removed.
- AO5. A stopped registered hosted site starts again with its data after a
  run.
- AO6. The one-time operation's deletion manifest contains only approved item
  identities; an approved item that changed, was replaced, or gained a keep
  reason (for example a lease) before apply appears as skipped.
- AO7. Run reports 1-7 after the change list space each former glob would have
  kept; report 8 and later do not.

## Risks and Assumptions

- **Risk**: an undeclared co-tenant using unlabelled anonymous volumes or
  same-user `/tmp` files on a dedicated host loses data. Mitigation: co-tenant
  declarations, idle window, open-file check, preview, the approved one-time
  list.
- **Risk**: trimming the build cache slows the next test build.
- **Assumption**: hosted-site registration plus its configuration identifies
  every hosted site's sources, images and data volumes.

## Readiness for Specification

- [x] Problem, affected users, and desired outcomes are explicit.
- [x] Goals and non-goals bound the product scope.
- [x] Primary and negative scenarios are covered.
- [x] Material constraints, dependencies, and risks are recorded.
- [x] Consequential choices are confirmed rather than inferred.
- [x] Acceptance outcomes are measurable and implementation-independent.
- [x] No blocking open questions remain.
- [x] No implementation plan, task list, contracts, or code changes are included.
- [x] The latest independent readiness review verdict is `PASS`.

**Readiness**: `READY FOR SPECKIT`

<!-- Set to READY FOR SPECKIT only when every readiness item passes. -->
