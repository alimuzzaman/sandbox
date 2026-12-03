# Feature Specification: Keep-set-first host cleanup routine

**Feature Branch**: `feat/keep-set-cleanup`

**Created**: 2026-12-03

**Status**: Draft

**Input**: Ready PRD [prd.md](prd.md) (authoritative). Specification configuration: Claude Opus 5.5 (medium). The PRD hook expects final validation by `gpt-5.6-sol High`; that model is not offered by any enabled provider, so the PRD was validated by GPT-6.2 Sol (Codex Office) and passed in round 8.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Daily run removes everything not needed (Priority: P1)

The host owner wants the daily cleanup routine to keep only what live workloads
need and remove every other Sandbox-owned item: idle checkouts, orphan Docker
volumes, unused image tags, build cache above the cap, `/tmp` leftovers and
expired runtime artifacts.

**Why this priority**: it is the only thing that stops the host refilling.

**Independent Test**: on a host fixture with live stacks, idle checkouts,
orphan volumes and a large build cache, run the routine; removable items are
gone, keep-set items remain, and the record shows space per category.

**Acceptance Scenarios**:

1. **Given** a checkout no container, job, lease, process or pin uses, idle for
   more than 24 hours, git-clean and pushed, **When** the routine runs, **Then**
   it is removed and recorded as idle.
2. **Given** an anonymous Docker volume attached to no container on a
   Sandbox-dedicated host with readable co-tenant declarations, idle for more
   than 24 hours, **When** the routine runs, **Then** it is removed.
3. **Given** an image tag that no container uses and that is not configured by a
   registered hosted site, older than 24 hours, **When** the routine runs,
   **Then** the tag is removed.
4. **Given** 28 GB of build cache, **When** the routine runs, **Then** eligible
   cache is trimmed least recently used first until total cache is at most
   10 GB or no eligible cache remains.
5. **Given** `/tmp` items of the Sandbox user older than 24 hours and not open,
   on a dedicated host with readable declarations, **When** the routine runs,
   **Then** they are removed.
6. **Given** the routine timer fires, **When** it plans, **Then** it applies its
   own recorded plan, and every removed item appears in the deletion manifest.

---

### User Story 2 - Nothing needed is lost (Priority: P1)

Workloads (hosted stacks, Miu, Infisical, active agent work) keep their
sources, images, data, recent and unpushed work, running or stopped.

**Why this priority**: data loss outweighs any saved space.

**Independent Test**: fixtures for each keep reason; run the routine; nothing
with a keep reason or unknown ownership is removed.

**Acceptance Scenarios**:

1. **Given** a registered hosted site that is stopped or whose containers were
   removed, **When** the routine runs, **Then** its source, configured images and
   data volumes are kept, and the site starts again with its data.
2. **Given** a checkout touched 3 hours ago, or with uncommitted or unpushed
   changes, or whose git or last-use state cannot be read, **When** the routine
   runs, **Then** it is kept as recent, unpushed or unverifiable.
3. **Given** a pinned item, **When** the routine runs, **Then** it is kept as
   pinned.
4. **Given** an unattached named volume with no Sandbox label, **When** the
   routine runs, **Then** it is kept and reported as unknown ownership.
5. **Given** a same-user `/tmp` directory matching a co-tenant declaration,
   **When** the routine runs, **Then** it is kept as co-tenant.
6. **Given** co-tenant declarations are missing or unreadable on a dedicated
   host, **When** the routine runs, **Then** anonymous volumes, dangling images,
   build cache and `/tmp` items whose ownership rests only on the dedicated-host
   rule are kept as unknown; Sandbox-labelled and Sandbox-root items are still
   handled.
7. **Given** an item that is opened by a process or contains a process's working
   directory, **When** the routine runs, **Then** it is kept as in use.

---

### User Story 3 - Safe failure (Priority: P1)

The routine must never treat missing evidence as permission to delete.

**Independent Test**: simulate unreadable Docker, registry, job ledger, lease
records and workspace ownership, and changes between plan and apply.

**Acceptance Scenarios**:

1. **Given** any safety evidence (container engine, hosted-site registry, job
   ledger, lease records, workspace ownership) is unreadable at planning,
   **When** the routine runs, **Then** no general pass removes anything and the
   record names the missing evidence; the expired-hosted-target pass keeps its
   own rules and is recorded separately.
2. **Given** a planned item is attached, touched, opened, given a lease or
   replaced by a new item with the same name after planning, **When** apply
   reaches it, **Then** it is skipped as changed and the rest proceed.
3. **Given** safety evidence becomes unreadable during apply, **When** the next
   item is revalidated, **Then** the run stops removing and records a partial
   outcome with the reason; the missing evidence is never recorded as a removal
   failure.
4. **Given** an item's size could not be measured in time, **When** it passes
   every ownership and keep-set check, **Then** it is removable, recorded as
   unmeasured, and freed space is recorded from filesystem capacity before and
   after.

---

### User Story 4 - Whole-disk attribution in every run (Priority: P2)

The owner reads one run record that explains the whole filesystem, so no
manual investigation is needed.

**Independent Test**: run on a fixture; the record reconciles used space.

**Acceptance Scenarios**:

1. **Given** a run, **When** it completes, **Then** the record shows used space
   = attributed (by category) + unknown ownership + unexplained, counting shared
   image layers once, and shows net filesystem change separately from space
   attributed to removals.
2. **Given** privileged reads are permitted without a prompt, **When** the run
   attributes space, **Then** Docker data-root internals, container log sizes
   and deleted-but-open files are attributed; **Given** they are not permitted,
   **Then** that space is unexplained with the reason "not readable without
   privilege" and the run still cleans.
3. **Given** a run, **Then** the record covers deployment sources, Docker
   images, volumes, build cache, container logs, Docker internals, `/tmp`,
   runtime, and home-directory leftovers (report only).
4. **Given** build cache cannot reach the cap, **Then** the record shows total
   cache, protected cache by reason, and the excess.

---

### User Story 5 - Pins replace name globs (Priority: P2)

**Acceptance Scenarios**:

1. **Given** legacy name-glob exclusions, **When** any general pass runs,
   **Then** globs protect nothing, and for the first 7 runs after the change the
   record lists the space each former glob would have kept; from run 8 on it
   does not.
2. **Given** the owner pins or unpins an item by name, **When** the next run
   plans, **Then** the pin is honored or released.

---

### User Story 6 - Preview and one-time approved cleanup (Priority: P2)

**Acceptance Scenarios**:

1. **Given** the owner previews, **Then** the same plan and attribution are
   produced and nothing is removed.
2. **Given** the owner approves an exact list of item identities, **When** the
   one-time operation applies, **Then** only approved identities are removed, no
   other pass runs (including the hosted-target reaper), and each approved item
   must still pass ownership, keep-set, age and revalidation rules at apply.
3. **Given** an approved item gained a keep reason (for example a lease),
   changed, or was replaced before apply, **Then** it is skipped.
4. **Given** an approved workspace whose own stack containers are not all
   approved, **Then** the workspace is skipped as incompletely approved.

---

### User Story 7 - Finished-job workspaces retire with their stack (Priority: P3)

**Acceptance Scenarios**:

1. **Given** a Sandbox workspace whose every job finished longer ago than the
   finished-job idle threshold, with idle or stopped containers of its own
   stack, its directory modified within the idle window by its own job, and no
   other keep reason, **When** a general pass runs, **Then** it is retired with
   its own stack's containers.
2. **Given** the same workspace with a pin, lease, unpushed or unverifiable
   work, a process using it, containers of another project, or a job not yet
   finished long enough, **Then** it is kept.

### Edge Cases

- Docker volume name truncated by compose (volume segment is a prefix of the
  checkout name): ownership matches by prefix, as today.
- A checkout directory with no `.git`: git state counts as verifiable-clean only
  when the directory is a Sandbox-materialized copy of a pushed commit;
  otherwise unverifiable and kept.
- Same image ID with several tags: removing one unused tag never removes an
  image a container uses.
- Build cache held by a running build: protected, counted toward the cap.
- Clock skew or future modification times: treated as recent.
- A hosted site unregistered between plan and apply: still kept for this run
  (revalidation only narrows).
- The routine timeout is reached mid-apply: partial, remaining items untouched.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The routine MUST compute one keep-set per run from live evidence
  and apply it to every general deletion pass (existing safe tier and new keep-
  set pass).
- **FR-002**: Keep-set members MUST include: items any container (running or
  stopped) uses, except finished-job workspaces (FR-012); registered hosted
  sites with their sources, configured images and data volumes; items bound to
  active jobs, leases or reservations; items opened by a process or containing
  a process's working directory; items modified within the idle window (except
  FR-012); checkouts with uncommitted, unpushed or unverifiable git state;
  pinned items; declared co-tenant items; Sandbox's installation, releases in
  use and runtime state.
- **FR-003**: Removal MUST require affirmative Sandbox ownership as defined in
  the PRD Ownership section; all other items MUST be reported with their size
  as unknown ownership and never removed.
- **FR-004**: A host MAY be declared Sandbox-dedicated with co-tenant
  declarations (paths, Docker labels, name patterns, image repositories). If
  the declarations are missing or unreadable, the dedicated-host rule MUST
  grant no ownership in any mode.
- **FR-005**: Covered categories MUST be: deployment checkouts, Docker volumes,
  image tags, build cache, Sandbox-user `/tmp` items, expired runtime artifacts.
- **FR-006**: The idle window MUST default to 24 hours and the build cache cap to
  10 GB, both configurable per host.
- **FR-007**: Build cache MUST be exempt from the idle window; eligible cache
  (owned, not pinned, not co-tenant, not held by a running build) MUST be
  trimmed least recently used first until total cache is at most the cap or no
  eligible cache remains.
- **FR-008**: If any safety evidence is unreadable at planning, general passes
  MUST remove nothing and record which evidence was missing.
- **FR-009**: Apply MUST revalidate each item against ownership and the keep-set
  immediately before removal, skip changed or replaced items, and stop with a
  partial outcome if safety evidence becomes unreadable.
- **FR-010**: Unmeasured size MUST NOT block removal; freed space MUST be
  recorded from filesystem capacity before and after.
- **FR-011**: Each run record MUST reconcile used space into attributed
  categories, unknown ownership and unexplained, count shared image layers
  once, show net change separately from removal-attributed space, and include
  privileged-read attribution only when permitted without a prompt.
- **FR-012**: A Sandbox workspace whose every job finished longer ago than the
  finished-job idle threshold MUST be retirable together with its own stack's
  containers even if its directory was modified within the idle window, unless
  it has a pin, lease, unpushed or unverifiable work, a process using it,
  containers of another project, or an unfinished job.
- **FR-013**: Name-glob exclusions MUST NOT protect anything in any general
  pass; the first 7 run records after the change MUST list the space each
  former glob would have kept.
- **FR-014**: The owner MUST be able to pin and unpin items by name and list
  pins.
- **FR-015**: The owner MUST be able to preview the routine with no removal.
- **FR-016**: The one-time operation MUST remove only approved item identities,
  run no other deletion pass, apply every rule at apply time, treat a workspace
  and its containers as separate identities, and skip a workspace whose
  containers are not all approved.
- **FR-017**: In the daily routine only, the expired-hosted-target pass MUST run
  first, unchanged.
- **FR-018**: Every removal MUST be recorded in a deletion manifest with item
  identity, category, reason and observed size (or unmeasured).
- **FR-019**: Existing command outputs MUST remain backward compatible; new
  record data is additive.
- **FR-020**: Home-directory leftovers, stopped containers and idle keepalives
  outside FR-012 MUST be reported, never removed.

### Key Entities

- **Keep-set**: items to keep in a run, each with one or more readable keep
  reasons.
- **Ownership verdict**: Sandbox-owned (with basis), co-tenant, or unknown.
- **Host cleanup policy**: dedicated flag, co-tenant declarations, idle window,
  cache cap, pins.
- **Run record**: outcome, per-category attribution, kept by reason, removed,
  unknown, unexplained, net change, legacy-glob report, manifest reference.
- **Approved list**: exact item identities for a one-time operation.

## Success Criteria *(mandatory)*

### Measurable Outcomes

Sizes in GB (10^9 bytes), sampled from filesystem capacity at the start and end
of each run.

- **SC-001**: After the one-time cleanup and the first new routine run on
  xspeed-dev, used space is at most 100 GB, or at the level the reviewed
  baseline shows reachable and the owner confirms; all registered hosted sites,
  Miu and Infisical pass health checks before and after.
- **SC-002**: For 7 consecutive daily runs afterwards, used space at each run's
  end stays within 20 GB of the post-cleanup level with no manual cleanup.
- **SC-003**: Each run record leaves at most 10% of used space unexplained, or
  names why it could not be read.
- **SC-004**: Zero removals of keep-set or unknown-ownership items across the
  regression scenarios of User Stories 2, 3, 6 and 7.
- **SC-005**: A stopped registered hosted site starts again with its data after
  a run.
- **SC-006**: One-time manifests contain only approved identities.
- **SC-007**: Run records 1-7 after the change list former-glob space; record 8
  and later do not.

## Assumptions

- Hosted-site registration plus its configuration identifies every hosted
  site's sources, images and data volumes.
- The routine runs on the host as the Sandbox user through the existing timer.
- xspeed-dev is declared Sandbox-dedicated by its owner; Miu and Infisical
  co-tenant declarations come from their operators before any dedicated-host
  deletion there.
