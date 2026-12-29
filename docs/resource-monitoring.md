# Resource Monitoring and Safe Cleanup

`sb resources` reports host storage, builds reviewable cleanup plans, and
applies only the exact candidates in a current confirmed plan. It is global:
run it from any directory, with no instance boot required.

## Run a storage-pressure monitor

`monitor` is the bounded, cache-only pressure pass. It resolves the configured
storage-monitor policy before constructing a host-facing service, then records
the capacity level, thresholds, automatic-cleanup decision, and retention
reap evidence for the selected target:

```sh
./sb resources monitor --json
./sb resources monitor --remote scaleway-sandbox --scheduled --json
```

The default budget is 900 seconds. `--scheduled` changes only the recorded
trigger; it grants no extra authority. `--dry-run` forces observation-only
cleanup and reaping, so it cannot delete resources, but the monitor still
writes its local last-run record and a dry reaping pass may persist a review
plan. Automatic reclamation and real reaping remain off unless their separate
policy switches are explicitly enabled. Warning and normal runs exit zero;
critical, unknown, policy-refused, and action-failed runs exit one so a caller
can surface them without parsing human output.

For a warning or critical result, review the exact next command printed by the
monitor (`resources plan --tier safe` for a warning and the confirmation-gated
safe cleanup command for a critical result). A policy or target refusal is
local and occurs before any host probe or service construction.

## Render or activate a schedule

The schedule lives on the machine that runs `sb`; it does not install anything
on the monitored remote. Render it first:

```sh
./sb resources schedule --json
./sb resources schedule --remote scaleway-sandbox
```

The plan is always `enabled: false` and contains the exact command, unit
contents, paths, and reverse commands. Linux renders a systemd user service and
timer; macOS renders a review-only launchd user plist. Both use the fixed command
`<sb> resources monitor --scheduled --json` (plus `--remote NAME` for a named
target), where `<sb>` is the absolute path of the `sb` found on PATH when the plan
is made (a symlink such as `~/.local/bin/sb` is kept as is), or this checkout's
own `sb` when PATH has none. Only absolute PATH entries count, and a path with
characters a unit file would reinterpret (such as `%` or a space) is refused with
`schedule_launcher_unavailable`. Activation installs exactly that launcher. Older
releases ran a bare `sb`: launchd never finds it, and systemd finds it only when
`sb` is on the user manager's PATH. Deactivate and activate such units again. The monitor runner owns overlap and returns
`status=skipped, reason=lock_held`, so systemd does not hide that result behind an outer
`flock`. Launchd reports missing native jitter and refuses activation because it cannot
enforce `schedule_timeout`. The plist label is `dev.sandbox.storage-monitor.<digest>`.
Older releases installed `com.wpdeveloper.sandbox.storage-monitor.<digest>.plist`
without a receipt. The plan reports it as `legacy_installed` (and a `legacy unit:`
line) without touching it; `--deactivate --confirm` unloads and deletes that file
when its label and command are exactly the ones Sandbox wrote, and refuses otherwise.

Installing or removing a timer is a protected local operation. It requires an
explicit confirmation and is never part of a render-only plan:

```sh
./sb resources schedule --remote scaleway-sandbox --activate --confirm  # systemd only
./sb resources schedule --remote scaleway-sandbox --deactivate --confirm
```

Systemd activation writes owner-safe units plus an owner-only installed-plan receipt and
runs the bounded transition on every request, even when files match. Deactivation uses that
receipt rather than current policy, so a removed remote can still be cleaned up. A failed
write before the scheduler transition restores the complete prior unit and receipt set.
Activation, receipt reads, rollback, and removal refuse symlinked or owner/mode-unsafe
scheduler-directory ancestors instead of following them. Unit and receipt reads are capped
at 256 KiB and malformed bytes refuse before any scheduler transition. Do
not activate a schedule until its target policy and live read-only monitor
evidence have been reviewed. Automatic reclamation and real reaping remain off
unless their separate policy switches are explicitly enabled.

### Policy defaults

The machine-level `resources.monitor` block is resolved from built-in defaults,
`sandbox.yml`, `$SANDBOX_HOME/sandbox.local.yml`, then the named remote's
`storage_monitor` override. The deletion switches are deliberately separate:

| Key | Default | Effect |
| --- | --- | --- |
| `warn_ratio` | `0.15` | warning at or below 15% free |
| `critical_ratio` | `0.05` | critical at or below 5% free |
| `auto_enabled` | `false` | permits the safe tier only when eligible |
| `auto_tier` | `safe` | the only accepted unattended tier |
| `auto_ratio` | `null` | inherits `critical_ratio` |
| `reap_enabled` | `false` | permits real retention reaping; otherwise dry-run |
| `reap_ttl` | `null` | inherits the reaper's seven-day default |
| `schedule_calendar` | `hourly` | init-system cadence |
| `schedule_randomized_delay` | `5min` | systemd jitter; launchd reports no native jitter |
| `schedule_timeout` | `30min` | bounded scheduled service runtime |
| `record_max_age_seconds` | `21600` | six-hour freshness window for `doctor` |

`auto_tier` is hard-limited to `safe`; thresholds must satisfy
`0 < critical_ratio <= warn_ratio < 1`, and the flags must be real booleans.
Invalid policy is refused before any host-facing service is built.

## Storage pressure in `sb doctor`

`sb doctor` reads one last-run monitor record per configured target plus the
local machine. It performs no network probe. A missing or stale record is a
failed check, not a healthy default, and includes the command needed to refresh
it:

```text
Storage pressure:
  ✓ local: normal — 411.2 GiB free of 926.4 GiB (44.4%), checked 12m ago
  ✗ scaleway-sandbox: WARNING — 24.1 GiB free of 193.7 GiB (12.4%), threshold warn_ratio, checked 41m ago
      → run `sb resources plan --tier safe --remote scaleway-sandbox` and review the candidates
```

## Inspect storage

Use fast status for capacity and cheap inventory:

```sh
./sb resources status --json
./sb resources status --remote scaleway-sandbox --json
```

On a remote, every status starts with what uses the space, one line per group:
Docker images and container layers (including build cache), Docker volumes, workspaces,
deploy sources, hosted stacks (their files), other Sandbox data, Miu folders, other
home folders, and the system. These groups partition one root-filesystem scan. The
summary names its age or identifies measurements from the current scan. The probe
sends this summary before starting the slow checks. When the engine replies within
the budget, the report also shows BuildKit's live logical cache size. The cache
figure overlaps allocated storage and carries `capacity_accounted: false`.
`--fast` reads the index without asking Docker.

The summary compares the allocated groups with current root-filesystem use.
If child measurements exceed a recorded parent, the report keeps the parent size
and marks `index_consistent: false`.
`unexplained` can include data written since the scan, deleted files that a process
still holds open, and filesystem overhead. When the measured groups exceed current
usage, the summary shows the excess and the scan's age. The excess measures a
difference between observations. Reclaim estimates come from the cleanup plan.
A new scan (`--deep --refresh --budget 1800 --detach`) updates the saved measurements.
A group without a number says `not measured`. In JSON, `data.storage_groups`
includes `grouped_bytes`, `unexplained_bytes`, `overage_bytes`, `index_source`
and `index_age_seconds`. Older servers may omit these fields.

Use a bounded thorough scan when worktrees, private engine volumes, backups, or
other slow categories need measurement:

```sh
./sb resources status --thorough --budget 60 --json
./sb resources status --remote scaleway-sandbox --thorough --budget 300 --json
```

A thorough scan measures the reclaim-relevant paths first: deploy worktrees,
runtime entries, and job artifacts, each group in one streamed `du -s` call, so
a path that finishes is kept even if the call runs out of time. The Docker
storage roots and host filesystem roots come after, also one `du` call per group.
Before walking, those roots are read from a cached host index younger than 6
hours (see below), if one exists. A path that a call did not reach is reported
`timed_out` without another `du` of its own. A category that ran out of budget
carries `reason: probe_budget_exhausted` and a `next_step` naming the durable
`--deep --refresh --detach` scan that finishes it, then `--fast` to read it.

Use deep attribution when the capacity-level unknown bucket remains large:

```sh
./sb resources status --deep --budget 120 --json
./sb resources status --remote scaleway-sandbox --deep --budget 600 --json
```

## One command for the whole host

On a large or nearly full host, a directory walk cannot finish inside an
interactive budget. Deep mode therefore keeps a **cached host directory index**
on the host itself, under `$SANDBOX_HOME/runtime/resources/directory-index.json`.

```sh
# rebuild the index and report the whole host in one command
./sb resources status --remote scaleway-sandbox --refresh --json

# always-available report: capacity plus the cached index, no disk walk
./sb resources status --remote scaleway-sandbox --fast
```

- `--refresh` walks each selected filesystem to depth 6 on the remote inline
  probe and depth 4 on the host-local worker, keeping every row at
  or above 32 MiB plus every row under a managed root (`$SANDBOX_HOME`,
  `deploy-src`, `runtime`, the containerd store) at any size, then stores the
  result. Default budget 900s, of which the walk keeps 90%. A large or busy
  host needs more: a 190 GB, inode-dense host took over 17 minutes, so give it
  `--budget 1800` and expect `complete: false` if it still runs out. An
  incomplete index is still used, still reported as incomplete, and is never
  allowed to replace a complete one, however old. The remote probe distinguishes
  a deadline, a row limit, and a walk error in directory coverage. A `du` exit that
  reports only vanished files can still provide a complete walk.
- `--fast` never walks and never inventories the engine. It answers from the
  cache, or says `directory_index.source = cache_missing` and tells the
  operator to run `--refresh`. Default budget 10s.
- Detached host-local workers honor the same `--refresh`/`--fast` cache mode.
  A refresh does not spend its budget repeating one `du` per managed path
  before the filesystem walk; the completed or partial frontier is persisted
  atomically. The remote probe answers its filesystem and volume breakdown
  from the rows already collected. The host-local worker can spend part of the
  remaining budget measuring missing managed paths in batches. Supplemental
  sizes stay separate from the filesystem rows and include measurement provenance.
- Plain `--deep` on a remote reuses a cached index younger than 36 hours, so last
  night's scan answers it; on this machine the limit is 6 hours. Otherwise it walks
  within its own budget, writing whatever it completed. A truncated walk is
  never allowed to replace a complete one.
- Every report states the index provenance: `source` (`scan`, `cache`,
  `cache_missing`, `not_measured`), `complete`, `stale`, `age_seconds`,
  `depth`, and `minimum_row_bytes`. When selected filesystems have different
  sources, the summary says `mixed` and per-filesystem metadata describes each index.

## Run a detached deep scan

For a scan that can outlive the interactive command, submit it to the durable
job supervisor. The worker runs the host-local resource adapter on the selected
machine, so a remote scan does not open a second SSH probe back to itself:

```sh
./sb resources status --remote scaleway-sandbox --deep --refresh --budget 1800 \
  --detach --request-id storage-refresh-20260823 --json
```

The response is an acceptance receipt, not a completed measurement. Keep the
returned `job_id` and poll the retained status and JSONL progress/result output:

```sh
./sb job-status JOB_ID --remote scaleway-sandbox --json
./sb job-output JOB_ID --remote scaleway-sandbox --stream combined \
  --wait-seconds 20 --json
```

Use the same request ID to replay an uncertain acceptance; it returns the
original durable job instead of starting a duplicate. The probe budget remains
finite, while the durable supervisor adds a bounded grace period for startup
and result publication. Treat `partial`, `timed_out`, `failed`, or missing
output as incomplete evidence and inspect the retained category coverage before
interpreting any residual.

The indexed result reports host filesystem roots, Docker storage roots, and
per-resource worktree, runtime, and Docker-volume sizes. The resource rows
carry `directory_index` evidence so a later cache-only read can reproduce the
same logical domain totals without another full inode walk.
Remote deep status uses those same indexed sizes, including supplemental managed
measurements, in its reclaim estimates. Reclaim eligibility still requires the
existing ownership, activity, and retention evidence.

Sandbox-managed directories are named by their path relative to the managed
root (`Sandbox home/deploy-src/<workspace>`); directories outside a managed root
stay anonymized as `entry N`.

## Never go blind

Capacity is published by the probe before any bounded work starts, and the
transport keeps the richest record it received. A probe that is killed
mid-measurement therefore still reports capacity as a `partial` result with
`remote_probe: probe_incomplete_capacity_only`, instead of failing the whole
command with `measurement_unavailable`. The probe re-publishes that record each time it
starts a step, so the outcome also names the step that was running when it was
killed (`phase`, for example `lifecycle_evidence`). A probe that raises reports the phase
it failed in (`probe_failed_in_<phase>`) and still returns every resource and
category outcome measured before the failure. A Docker storage or host
filesystem step that raises is isolated: that category alone reports
`unavailable` with `reason: category_failure_isolated`, an `error_type`, and a
`next_step`, and the rest of the scan continues. Root-only paths such as
`/var/lib/docker` are treated as present when the probe user cannot stat them,
so the elevated walk measures them instead of the scan crashing.

Human output leads with the unattributed share of used capacity, and shouts it
when it is 10% or more. Category outcomes that are not complete carry
`measured_bytes`, `measured_count`, and `unmeasured_count`, so a partial
category reports what it did measure rather than looking like an empty one.

The engine inventory (containers, volumes, networks, images, build cache) runs
before the directory walk and gets its own bounded phase: 10% of the probe
budget, never less than the 15s default budget and never more than the budget
itself. Each `docker` call inside that phase keeps its per-call bound scaled by
the same factor, so a bigger `--budget` actually buys a slower engine more time
instead of leaving the bounds pinned at their 15s-budget values. At the default
budget the bounds are unchanged. This matters on a host with many images:
`docker image inspect` over a batch of 32 takes over 5s there, so at the old
fixed 5s bound `docker_images` timed out no matter how large `--budget` was.
A category that still exhausts its share reports `timed_out` rather than
silently returning zero.

`docker inspect` exits non-zero when any single identifier has disappeared, yet
it still emits the objects it did resolve. The engine inventory keeps that
payload and reports the category as `partial`, because a container removed
between `docker ps -aq` and the inspect call must not discard the rest of its
batch, and the remaining batches are still inspected. A non-zero exit with no
usable payload stays `unavailable`.

Engine inventory reads request structural redaction from the bounded process
runner. Text redaction rewrites a secret-shaped `NAME=VALUE` without regard for
the quoting around it, so inside JSON it consumes the closing quote and leaves
the document unparseable. Container inspect output is the case that hits this,
because only it embeds process environment variables. The runner therefore
parses the payload first, redacts every string inside the parsed structure, and
re-serializes it compactly as UTF-8, so a payload that fits the byte bound does
not fall back merely because JSON escaping or whitespace expanded it. A payload
that is not usable JSON, or one that would exceed the output bound once
re-serialized, still falls back to text redaction; `json_output` never widens
what a caller can see, and malformed/over-limit inventory remains unavailable.

Elevated measurement commands are bounded with `timeout` inside `sudo`: an
unprivileged probe cannot signal a root child, and killing only the direct
`sudo` process leaves the real worker holding the pipe and overruns the budget.

Deep mode implies `--thorough` and is status-only. It inventories mount
topology before walking, measures only the root, Sandbox-home, Docker-data,
and typed managed-root capacity scopes, and uses one-filesystem scanner mode.
Same-device nested-mount limitations remain explicit coverage rather than an
unconditional exclusion guarantee. `capacity_scope_id` identifies the capacity
boundary used for reconciliation: bind/nested mounts sharing a scope are
measured and counted once. Public records expose opaque mount and scope identities plus safe mount
flags, never mount sources or managed-root paths.

Typed managed roots come only from existing read-only typed repositories. They
select a containing filesystem but do not disclose their path, registry key, or
other locator in a finding. Virtual, unrelated, unavailable, and duplicate
mounts remain explicit coverage records rather than becoming scan targets.

Sandbox uses an already installed `gdu` for directory ranking when available
and falls back to standard allocated-block `du` when `gdu` is unavailable or
fails before yielding usable partial output; the capability record reports that
fallback. It never installs host packages during a scan. Existing passwordless,
non-interactive `sudo -n` may improve visibility, but missing privilege is
reported as partial coverage instead of prompting.
On inode-dense hosts using the standard fallback, use a larger finite budget;
completed entries and parseable output are retained when a walk times out or returns
an error. A bounded local or remote request is expected to return within its budget
plus five seconds.

A scan reports raw total, used, available, attributed, unknown, and estimated
reclaimable bytes. Each resource includes an owner or ownership gap, lifecycle
classification, measurement state, and decision evidence. Timed-out and
unavailable measurements remain unknown; they are never reported as zero.
Thorough human output prints the category currently being measured.

Remote thorough scans also read the remote instance registry and durable-job
registry through their typed read-only repositories. They use that evidence to
distinguish active or retained workspaces from exact stale candidates. Host filesystem
roots and Docker storage roots are reported separately from nested
workspace/volume/image/build-cache detail so nested bytes do not inflate
capacity attribution.

Deep reconciliation separates filesystem used capacity, observed allocated
directory blocks, deleted-open allocated blocks, overlapping logical Docker
values, accounted bytes, overage, and the residual unexplained gap. It reports
both capacity drift and attributed-allocation drift; each is material only when
it exceeds the greater of one percent of used capacity or 64 MiB. A
capacity-scope mismatch makes the result partial and prevents it being combined
with the ordinary capacity summary. Capacity and the deep pass read the same
live filesystem moments apart, so a scope match tolerates the same materiality
threshold used for drift rather than requiring exact byte equality. Ranked
directory names outside a managed root are intentionally anonymized.

Deleted-open evidence uses `lsof +L1` field output when available, accepts
only regular zero-link records, deduplicates stable file identity where
available, and maps allocated blocks to a selected filesystem. It aggregates
safe process identity without file names or process arguments. Missing
elevation, inaccessible processes, incomplete allocated-block metadata, and
platform link-count limits are partial coverage—not zero bytes.

Docker image, container, volume, and build-cache detail reports observed,
unique, shared, activity, and potentially reclaimable logical values. These
diagnostics are always non-capacity-accounted: shared layers, writable layers,
volume data, and logical cache values must not be added to an already measured
Docker data-root allocation.

Remote Docker IDs are inspected in bounded batches. Rows delivered before a
container race, malformed response, or timeout are retained and the category
is marked `partial` or `timed_out`; an empty or unavailable category never
authorizes cleanup.

Review `deep_attribution.coverage`, capabilities, and filesystem limitations
before treating the residual as genuinely unlocated. Every discovered
filesystem and category says whether it was complete, partial, not selected,
unavailable, timed out, cancelled, or disconnected, and whether privilege was
sufficient. Coverage errors and excluded nested/virtual/unrelated mounts stay
visible. A nonzero residual after complete coverage can still represent
filesystem metadata, reserved blocks, snapshots, copy-on-write behavior,
sparse-file differences, hard-link allocation, or live capacity/attribution
drift.

`--cancelled` is an explicit non-interactive test seam valid only for
`resources status`; MCP `resource_status(cancelled=true)` exposes the same
pre-cancelled request state. Cancellation is not a cleanup action and any
already returned valid evidence remains structured with a `cancelled` terminal
status. A remote disconnect after a valid payload similarly retains it with a
`disconnected` terminal status; total transport loss returns unavailable rather
than fabricated partial evidence.

The durable `--detach --request-id` mode is available for `resources status`
only. Plans and cleanup use their normal bounded plan/apply flow and do not
accept a detached request identity.

Deep findings do not create deletion authority. An exact finding may reference
`existing_cache_scope` or `existing_stale_scope` only when the ordinary
resource inventory independently establishes that same uniquely named
resource as eligible. Deleted-open files and anonymous host directories require
manual operator review; shared or active engine data remains monitoring-only.
Plan and cleanup continue to use the existing ownership, liveness, retention,
confirmation, and exact-target controls.

## Review a cleanup plan

Planning is read-only:

```sh
./sb resources plan --scope cache --thorough --budget 60 --json
./sb resources plan --scope stale --thorough --budget 90 --json
```

`cache` includes only eligible exact unused Sandbox-labelled images and build
cache. Download cache requires positive idle proof and currently stays unverified.
Containers, networks and terminal-job artifacts are outside this scope.
A provisioned named remote may include
immutable build-cache records that its engine explicitly marks reclaimable;
each record must also be an unused private root record and is planned and
revalidated by exact build-cache ID. Buildx logical record sizes can overlap,
so receipts keep logical item bytes separate from the observed filesystem
capacity delta, which concurrent writes may also affect. It never includes named persistent volumes,
host logs, package caches, retained backups, active resources, or unmanaged
data.

`stale` is a separate higher-risk scope. A worktree or named volume is eligible
only with positive Sandbox ownership, a measured size, and complete evidence
that no registry, live container, retained job, backup, permanent host, or
mount protects it. Names and age alone are insufficient. Remote providers
read remote registry/job evidence through typed repositories and exclude persistent resources
when that evidence is missing, invalid, or unavailable.

Plans expire after 15 minutes, bind to one host identity, and store internal
locators only in owner-readable records under
`$SANDBOX_HOME/runtime/resource-plans/`.

Plan kinds are separate. A `cache` or `stale` plan (`resources plan --scope`)
is applied with `resources cleanup --plan-id ID` and no `--tier`. A `safe`,
`tmp`, or `all` plan (`resources plan --tier T`, or a `workspace reap` dry run)
is applied with `resources cleanup --tier T --plan-id ID`, naming the same tier
it was planned with. A plan of the other kind, or a tier plan given a different
`--tier`, returns `plan_kind_mismatch` before the plan is begun, before target
comparison, and before any host mutation.

## Apply a reviewed plan

Confirmation is mandatory. For a `cache` or `stale` plan:

```sh
./sb resources cleanup --plan-id PLAN_ID --confirm --json
```

A tier plan needs its tier: see [Plan and apply](#plan-and-apply).

Apply accepts no caller-supplied paths or engine IDs. It loads the stored plan,
checks target identity and expiry, re-observes every candidate, and uses only
exact path or engine removal. If ownership, liveness, retention, or mount
evidence changed, the item is skipped. Broad Docker prune operations are not
used.

On a remote, a stale workspace checkout is removed by the host's guarded reclaim
executor, the same one `--tier` cleanup uses, through its own `reclaim_checkout` action.
It holds the host reclaim guard, which checkout publication and job admission also take,
from its checks to the removal. Under the guard it first checks that the path is still the
device and inode the cleanup revalidated (`candidate_replaced` otherwise) and that no
lease was set since (`workspace_lease`). It then checks hosted sites, mounts, running and
retained jobs, admission reservations, and every container, volume and network of the
workspace's Compose projects, `sandbox-<workspace>-<label>` instances and network-only
projects included, and removes the checkout by descriptor, only while its device and inode
are the reviewed ones. The action never stops or removes a container, volume or network, and does not run the
network range sweep that a reclaim run ends with:
a checkout whose stack still has any is kept (`stack_teardown_incomplete`). Container evidence that cannot be read keeps it too
(`container_evidence_unreadable`), as does a host without a container engine. The plan
also leaves out a checkout with an unexpired workspace lease (`workspace_lease`) or a
running instance of its stack (`live_compose_project`).

The remote `remove` action removes only the download cache (`runtime/dl-cache`
exactly), by descriptor, without following a link or entering a mount. It answers
`worktree_requires_reclaim` for a checkout and `path_outside_managed_roots` for any
other path. These checks run on the remote, so a controller-only upgrade protects
nothing: run `sb remote service migrate`. An older controller sending `remove` for a
checkout to an upgraded remote gets `worktree_requires_reclaim` and keeps the checkout.

The reclaim executor accepts only the shapes reclaim plans hold: a `worktree` directly
under `deploy-src` (not `hosts`), a `runtime` scratch directory directly under `runtime`
named `.drive-volume-fallbacks-*`, and a workspace-scoped `volume`. Any other path fails
as `path_escape` and any other kind as `unsupported_resource_kind`, so the job registry
and job folders, hosting state, leases, recovery data, releases and receipts are never
targets, whoever sends the request. A scratch directory naming containers to stop or
remove is refused (`unexpected_container_references`). A base checkout (not a workspace)
that any container binds, directly or through a parent directory, is kept. After a
removal, the executor drops a workspace record only when that record's own checkout is
the removed path and is gone (`workspace destroy --removed-checkout`, checked under the
workspace lock); otherwise the record is left pending.

Mixed versions: a remote older than the `reclaim_checkout` action reports no checkout
identity, so stale cleanup never asks it, reports `checkout_reclaim_unsupported` and
keeps the checkout and its stack. Run
`sb remote service migrate` to remove stale checkouts on that remote.

Completed, expired, replayed, mismatched, and indeterminate plans are refused.
A remote timeout is not retried automatically because the deletion result may
be ambiguous. Cleanup output itemizes removed, skipped, failed, timed-out, and
already-absent resources, compares capacity before and after, discloses drift,
and writes an owner-readable run receipt.

Do not confirm a plan until its candidates and exclusions have been reviewed.
Use a disposable fixture for mutating validation; monitoring and planning are
safe against permanent hosts.

Remote plans are bound to the host identity emitted by the authenticated probe.
When applying a plan from a fresh client process, Sandbox performs a bounded
cache-only identity probe before comparing the persisted target; a failed probe
refuses the apply as `remote_target_unavailable` rather than using a client-side
fallback identity or touching the host.

For the legacy cache/stale scopes, the same confirmation-gated one-click form
is available when a scope is supplied:

```sh
./sb resources cleanup --scope cache --remote scaleway-sandbox --confirm --json
```

The command creates the scoped plan, then applies that exact plan. Without
`--confirm`, it refuses before scanning or creating a plan.

## Tiered reclamation of deployment storage

`--scope cache|stale` reclaims engine and cache resources. `--tier safe|tmp|all`
is the separate, deployment-storage path: it classifies every entry of
`$SANDBOX_HOME/deploy-src`, selects candidates by lifecycle class and retention,
and writes a deletion manifest before it removes anything. The two are mutually
exclusive on one invocation.

Reclaim planning spends its finite probe budget only on the lifecycle,
workspace, container-engine, and deployment evidence that can authorize or
refuse a candidate. It does not run the separate capacity deep-attribution
pass; use `resources status --deep` when that diagnostic is needed.

### Lifecycle classes

Every deployment entry gets exactly one class, first match wins:

| Class | Meaning |
|---|---|
| `PROTECTED` | hosted site, registered instance, active job, symlink, or a path outside the managed roots |
| `LIVE` | a running container binds it |
| `STOPPED` | a container exists for it but is not running |
| `REGONLY` | the workspace index references it, but no container exists |
| `BASE` | no workspace marker in the name — a base deployment target |
| `ORPHAN` | a workspace directory with no container, no registry record, and no index record |
| `UNKNOWN` | the container inventory was unavailable, so no class can be proved |

`status` prints per-class counts and byte totals, index-versus-disk drift in both
directions, and the per-tier candidate totals:

```sh
./sb resources status --remote scaleway-sandbox --deep --budget 180
./sb resources status --remote scaleway-sandbox --fast     # cached index only
```

`--fast` skips the engine inventory, so LIVE/STOPPED cannot be proved and those
entries are reported `UNKNOWN` with reason `container_inventory_unavailable`
and zero candidates at every tier. That is deliberate: a fast report never
authorises a deletion.

The same fail-closed rule applies to any partial or unavailable inventory
probe. Workspace-scoped package volumes are reported as protected with
`container_inventory_unavailable` until the container inventory is complete,
and with `deployment_inventory_unavailable` until the deployment/workspace
listing is complete. An absent mount or workspace row in incomplete evidence
never authorises a volume deletion.

### Tiers

| Tier | Adds |
|---|---|
| `safe` | ORPHAN entries, released entries, expired registry-only entries, and their workspace-scoped package volumes |
| `tmp` | `safe` plus disposable runtime scratch (`.drive-volume-fallbacks-*`) |
| `all` | `tmp` plus expired STOPPED workspaces, expired one-shot BASE deployments, and released entries that still have a running container |

Tiers are strictly nested and the nesting is asserted by tests.

### Safety rules enforced in code

- **Volumes are deny-by-default.** Only a name matching
  `sandbox-<workspace>_<name>node-modules`, where `<workspace>` contains a
  workspace marker, is ever eligible — and only when its owning workspace is
  itself a candidate or genuinely absent. Compose truncates long project names,
  so the owning-workspace check is prefix-aware: matching exactly once labelled
  a live workspace's volume "orphaned" on the real remote. Everything else,
  including volumes the engine reports as unused, is refused with
  `volume_not_workspace_scoped`. This is what keeps `lenzora-postgres-data`,
  `sandbox-amarsonar-bangla-public_wordpress-db`, `wordpress-uploads`, and
  `lenzora-storage` out of every plan.
- **Hosted sites are untouchable.** `deploy-src/hosts/**` and any entry naming a
  site registered under `$SANDBOX_HOME/runtime/hosts/` are refused at every
  tier, and again host-side immediately before removal.
- **In use means activity, not a process.** An entry is in use when an active
  job binds it, an unexpired lease covers it, or its modification time is inside
  the retention window. A running container produces the `LIVE` class — which
  keeps it out of `safe` — but an idle keepalive container cannot outvote an
  explicit release or an expired window.
- **Stray containers (spec 080).** A workspace checkout can be held by a
  container a job started without Compose (a browser-test container with a
  docker-generated name). The plan lists it under `remove_containers`, with its
  image, mounts, networks, state, creation and start times and a fingerprint,
  only when every mount is a bind whose source (as written and resolved) is the
  checkout or below it, it has no named or anonymous volume or tmpfs mount, it
  uses only the default bridge network, its restart policy is none, and it has
  no Compose, stack, swarm or Sandbox label and no `sandbox-` name. Any other
  bound container keeps the workspace in `skipped` with
  `bound_container_protected` and `protected_containers` naming the rule; a
  container of another Compose project gives `foreign_compose_project`, and
  more than 10 strays give `too_many_stray_containers`. Before acting, the host
  lists every container bound to the checkout again: an unplanned one
  (`unplanned_bound_container:<id>`) or a planned one whose fingerprint changed
  (restarted, new mount, label or network, or replaced;
  `container_evidence_changed:<id>`) fails the candidate with
  `stack_teardown_incomplete` before anything is touched. An inspect that
  leaves any requested ID unaccounted for (neither returned nor reported gone)
  refuses as well. Each planned stray is then inspected once more and written
  to the manifest (`kind: stray_container`, with its fingerprint), stopped,
  inspected again (it must now be stopped), and removed (`docker rm`, never `-f`, never a prune), before
  the Compose project and then the checkout. Docker has no compare-and-remove,
  so the gap between each fresh inspect and its stop or remove is the one
  window left; a restart in it fails the remove, which refuses a running
  container. A stray started with `--rm` removes itself on the
  stop; a remove that answers `No such container` or `removal ... already in
  progress` counts only once an inspect (retried for up to about 10 seconds)
  shows the container gone. Any other remove error fails the candidate. A stray already gone counts as removed,
  so a rerun after a crash converges; a stop or remove failure keeps the
  checkout and names the container. A plan made before this change names no
  strays, and the host refuses an unlabeled bound container as before. The
  remote probe applies this only after `sb remote service migrate`.
- **Mounts and root-owned trees.** Before the stack teardown the host reads
  `/proc/self/mountinfo` and skips a path with a mount point at or below it
  (`mount_inside_target`) or when the table cannot be read
  (`mount_table_unreadable`). Removal then walks from the Sandbox home by
  descriptor, opening every component with `O_NOFOLLOW`; it never crosses a
  device or enters a mount point (or a same-filesystem bind mount root) and
  removes the path only while its device and inode are the ones read before
  the teardown (`candidate_replaced` otherwise). A permission failure is
  retried once through `sudo -n python3 -I` running that same walk, never
  `rm -rf`, and the path is stat'ed again. If anything remains, the outcome is
  `failed` with `partial_removal_detected` and its bytes are excluded from the
  reclaimed total. A partial delete is never success.
- **Growth exclusion.** The plan records `(size, mtime)`; the apply refuses a
  candidate whose mtime advanced (`candidate_modified_since_plan`). A size
  difference with an unchanged mtime is a measurement race, not growth, and is
  not an exclusion.

### Plan and apply

```sh
./sb resources plan    --remote scaleway-sandbox --tier safe
./sb resources cleanup --remote scaleway-sandbox --tier safe --confirm
./sb resources cleanup --remote scaleway-sandbox --tier safe --plan-id ID --confirm
```

`plan` has no side effects on the target host and lists, per candidate, the
path, bytes, mtime, class, tier, and reason — plus everything it skipped and
why. `cleanup` without `--plan-id` creates and executes a plan in one call (the
one-click path) and still stores the plan id.

In the web panel, **Clean up storage** requires a reviewed plan with complete
deployment and engine inventories before it can apply. A size from the
directory index is marked `cached` in the inventory. Workspace materialization
locks stay outside every cleanup tier because an interrupted operation can
retain its lock for recovery.

**Full rescan** (formerly "Rebuild attribution") reads storage and containers
again, for up to 180 seconds, and starts the folder walk in its own
`systemd --user` unit, `sandbox-storage-index`, because a large server needs 20
minutes or more. The walk has one hour, runs at low priority, and goes on after
the page is closed. A second request finds it running and starts no other. On a
host without a user manager the walk runs inside the 180 seconds instead.

The panel shows **Accounted for**, **Not explained** and **Indexed folders**
only from a walk that finished within the last 48 hours. Otherwise it shows
"not measured yet" and says whether the last walk is too old, was cut short or
never ran, and whether one is running now. Without this, a walk that was cut
short made "Not explained" look like lost space. A complete folder scan can
still leave other checks partial. The breakdown names checks that were
skipped, ran out of time, or could not be read. The
[daily cleanup](#scheduled-safe-cleanup-on-a-remote) keeps the index current.
A remote needs `sb remote service migrate` to pick up these changes.


The CLI treats a plan budget as an end-to-end deadline, including startup and
the remote control transport grace window. A remote plan therefore receives a
slightly smaller provider budget so the caller gets either the complete plan or
a typed timed-out envelope before the requested deadline; it never waits past
the budget without evidence.

Execution is resumable and idempotent. An interrupted run leaves its plan
`in_progress`; re-running the same plan id resumes it and reports `resumed:
true`. A completed plan id is refused (`plan_already_used`); re-running the same
*tier* is always safe and reports `already_absent` for anything already gone.

### Deletion manifest

Before each removal the host appends an `intent` record, and after it an
`outcome` record, to
`$SANDBOX_HOME/runtime/resources/deletions/<run_id>.jsonl` (mode `0600`,
append-only, `fsync` per record). No temporary file is used, so the manifest
works on a filesystem with zero free bytes; if the manifest cannot be created,
the whole run is refused with `manifest_unavailable` rather than deleting
unrecorded. Each intent names the path, bytes, class, tier, reason, trigger and
time, which is what makes "what happened to X" answerable afterwards.

The trigger says which path started the run: `manual` (`resources cleanup`),
`reap` (`workspace reap --confirm`), `scheduled_auto` (automatic safe-tier
reclamation from the storage monitor) or `scheduled_routine` (the remote
cleanup routine below). Manifests are kept; nothing prunes them.

Every one of those paths ends in the host probe's `reclaim` step, which takes
the host-wide reclaim guard `$SANDBOX_HOME/runtime/resources/reclaim-host.lock`
before its first manifest line. It refuses with `host_reclaim_busy`, writing
nothing, when another reclaim holds the guard or a hosting apply holds one of
`/run/lock/sandbox-hosting-caddy.lock`, `/run/lock/sandbox-edge-nginx.lock` or
`/run/lock/sandbox-docker-pool.lock`. `resources cleanup` reports that as
`status: "skipped"` and the reviewed plan stays retryable.

The run holds the guard for one candidate at a time: its rechecks, its removal
and the reconciliation of its records. It releases the guard before the next
candidate, and after a workspace it pauses briefly so a waiting checkout
publication (`sb job-start --remote`) can take the shared guard first.
Publications wait up to 15 seconds for that gap. A candidate whose guard stays
held for 30 seconds is skipped as `host_reclaim_busy`; after two such skips in
a row, the remaining candidates are skipped the same way.

An exclusive holder writes a small record into the guard file and clears it
before release. The record holds only the holder kind (`checkout_reclaim`,
`keepset_reclaim`, `cleanup_routine`, `ci_teardown`, `stack_reaper`), the pid
and the start time. A refused publication names the holder in its busy reason,
for example `workspace_materialization_busy (checkout_guard_held) (held by
checkout_reclaim pid=12345 for 12s)`. A missing, malformed or stale record
(its pid is gone) gives the bare cause.

After removal the host reconciles: registry records whose root is gone are
dropped through the typed repository, feature-owned lease files are removed, and
workspace index records are dropped through `sb workspace destroy
--workspace-id`. A host whose runtime predates that command reports
`index_pending` with status `partial` instead of implying the index is clean.

`sb workspace destroy` on a job workspace follows what the workspace owns. A
job-reference workspace removes only its own directory and reports the
referenced checkout as `checkout_retained`; remove that checkout with
`./sb workspace release <checkout-name> --remote R` and
`./sb workspace reap --checkout <checkout-name> --remote R --confirm` (`--checkout GLOB`
limits the sweep to matching checkouts while keeping every safety protection and
allowing unmeasured sizes). A CI-materialized workspace whose
checkout still exists is refused with `workspace_cleanup_owned_by_job`, because
only terminal job cleanup or `sb workspace reap --confirm` may remove that
checkout. Once the checkout is gone, destroy drops the index record and reports
`checkout_absent`. Every refusal happens before the record is marked
`destroying`, so a refused destroy leaves the workspace `ready`, not
`indeterminate`.

### Retention

```sh
./sb workspace release <name> --remote R          # done with it, reclaim now
./sb workspace ttl <name> --ttl default --remote R   # undo a release or a ttl
./sb workspace ttl <name> --ttl 14d --remote R    # keep it longer
./sb workspace reap --remote R --dry-run                       # what would expire
./sb workspace reap --checkout <name> --remote R --dry-run     # preview one checkout
./sb workspace reap --checkout <name> --remote R --confirm     # reclaim only that checkout
./sb workspace reap --remote R --confirm                       # reclaim all expired
```

`<name>` is the checkout's directory name under `deploy-src`. Look for it
in the on-disk section of `sb workspace list --remote R` (or use
`sb workspace list --local` on the host). `reap --dry-run` previews cleanup
eligibility. `release` and `ttl` refuse an unknown checkout name with
`workspace_not_found` before writing a lease. For a job's workspace label
the refusal lists matching checkouts. Select the directory yourself because
jobs with other labels can share it. `--ttl default`
removes a release or a ttl, also one whose checkout is gone.

The default retention window is **7 days** for workspaces and 7 days for
one-shot base deployments. Leases live in
`$SANDBOX_HOME/runtime/resources/leases/<name>.json` (mode `0600`); the name
grammar is path-free. `reap` is a dry run unless `--confirm` is passed, and it
never touches disposable runtime scratch — that stays with `--tier tmp`.
`reap --tier safe|tmp|all` narrows the sweep (default `all`). `--checkout GLOB`
(repeatable, also `--include GLOB`) restricts the sweep to matching checkouts
(and their workspace-scoped volumes) while keeping every safety protection,
allowing unmeasured sizes on the named checkouts, and reporting how many other
entries were omitted. `--exclude GLOB`
(repeatable) keeps candidates whose name matches, and `resources.reclaim_exclude`
in `sandbox.local.yml` holds a persistent list (for example `["lenzora*"]`).
Excluded items are reported as skipped with reason `excluded_by_request`
(`--exclude` takes precedence over `--checkout`).
Exclusions only remove candidates; PROTECTED and LIVE entries stay protected.

### Threshold alerting

`status` classifies free-space pressure: `warning` below 15% free, `critical`
below 5%. Automatic reclamation is **off by default** and, when enabled, may
only ever run the `safe` tier; every automatic run is recorded in the manifest
with `trigger: "scheduled_auto"`.

### Scheduled safe cleanup on a remote

A remote can clean its own safe-tier waste on a timer, without an operator
session and without the operator machine being on:

```sh
./sb resources routine --remote R --enable --confirm \
    [--cadence EXPR] [--timeout SPAN] [--exclude GLOB ...]
./sb resources routine --remote R --status [--json]
./sb resources routine --remote R --disable --confirm
```

`--enable` and `--disable` are protected (`protected_operation` without
`--confirm`, nothing sent). All three go through the authenticated control
service (`POST /resources`); no SSH is opened.

- **What a run removes**: exactly what `workspace reap --tier safe --confirm`
  would, planned fresh each run: the `safe` tier (ORPHAN entries, released
  entries, expired registry-only entries and their workspace package volumes).
  Disposable runtime scratch and STOPPED workspaces are never touched, and
  PROTECTED, LIVE and hosted entries stay protected. The run first plans, refuses with `inventory_incomplete` (removing
  nothing) unless the inventory is complete, records `nothing_to_do` without a
  manifest when the plan is empty, and otherwise executes that plan with
  `trigger: "scheduled_routine"`, writing each intent before its removal.
- **Cadence**: a systemd `OnCalendar` expression (default `daily`; for example
  `weekly`, `*-*-* 03:00:00`, `*:0/30`), at most 128 characters, validated on
  the host with `systemd-analyze calendar` before anything is written
  (`invalid_cadence`). The monitor's `schedule_calendar` is not used.
- **Bound and jitter**: `--timeout` defaults to the remote's resolved storage
  monitor `schedule_timeout` (30 minutes) and must be 60 seconds to 6 hours;
  the jitter is the monitor's `schedule_randomized_delay` (5 minutes, at most a
  day). Both are resolved on the operator side by `monitor.resolve_policy(R)`
  and validated again on the host (`invalid_timeout`). The run stops at its own
  bound and records `timed_out` with what it removed before stopping; the unit's
  `TimeoutStartSec` (bound + 60 seconds) is the init-system backstop, and a
  record left open past it is finalized `timed_out` (`run_bound_exceeded`) by
  the next run or status read.
- **Exclusions**: the effective set is the routine's `--exclude` globs (at most
  32, each at most 128 characters, no `/` or control characters, brackets
  balanced; else `invalid_exclusion`) plus the host's own
  `resources.reclaim_exclude`. An excluded workspace's package volume is kept
  too. Skipped items carry `excluded_by_request`.
- **Storage scan**: each run checks the folder index after its removals, so the
  index does not count what the run deleted, and also when the reclaim guard is
  busy. If the previous run `timed_out`, the check comes first instead, so a
  host whose runs keep timing out still gets its scan. If a complete index is at
  least 20 hours old or missing, the run starts the same read-only background
  walk as **Full rescan**. Its own unit and time limit let it outlast the run. The run record's `storage_index` says `started`, `running`,
  `fresh` or `unavailable`.
- **Busy host**: the run checks the reclaim guard and the hosting apply locks
  first. If either is held it records `skipped_busy` and tries again at the
  next period; a run never waits.
- **Host requirements**: a systemd user manager (`systemd_unavailable`) with
  lingering on for the service user (`linger_disabled`). The operator's
  runtime revision may differ from the host's: the timer runs the host's own
  `sb`, and the host refuses any request field it does not know. Enable still
  sends the local revision, because hosts installed before this change refuse
  `runtime_revision_mismatch` when it differs; migrate such a host once.
- **Installation**: one `sandbox-cleanup-routine.service` (oneshot, `UMask=0077`)
  and `.timer` (`Persistent=true`) under `~/.config/systemd/user/` of the
  service user. The service runs the fixed argv
  `<sb-src>/sb resources routine --routine-run --json`; `--routine-run` is the
  hidden host-side entry and refuses `--remote`. Re-enabling replaces the
  settings and leaves exactly one timer; a failed install restores the prior
  units and config (`routine_install_failed`). Disable runs
  `systemctl --user disable --now`, deletes both unit files and keeps the run
  history; disabling an absent routine is an idempotent success, and a failed
  disable keeps the units (`routine_remove_failed`).
- **Status and retention**: status reports the routine settings, effective
  exclusions, `enabled_revision`, `last_run_revision`, the timer's `next_run`
  and up to 30 runs newest first. Each run has its outcome (`reclaimed`,
  `nothing_to_do`, `skipped_busy`, `timed_out`, `refused`), bytes reclaimed,
  removed and skipped counts with skip reasons, its runtime revision, and a
  manifest reference only if it attempted removal. Records live in
  `$SANDBOX_HOME/runtime/resources/cleanup-routine/` (files `0600`, directories
  `0700`); the 31st record prunes the oldest. Status never returns SSH targets,
  tokens or file contents. A run that ends `skipped_busy`, `timed_out` or
  `refused` exits non-zero, so systemd shows the service as failed.

### Keep-set cleanup routine (spec 090)

A host can switch its routine from the safe-tier pass above to a keep-set
pass: keep only what live work needs and remove every other item Sandbox
owns. It is opt-in per host, in that host's own `sandbox.local.yml`:

```yaml
resources:
  cleanup_policy:
    mode: keep_set          # absent or legacy: the routine above, unchanged
    idle_window: 24h        # default 24h
    build_cache_cap: 10GB   # default 10GB
    reap_dirty_deploy_src_after: 7d  # default off; minimum 24h
    dedicated: true         # the host runs Sandbox plus the co-tenants below
    cotenants:              # required for the dedicated-host rule
      - name: miu
        tmp_globs: ["miu-ci.*", "miu-ci-config.*", "miu-ci-mirror-*", "miu-check-*",
                    "miu-gmail-check-*", "miu-test-*", "miu-clip-*", "miu-sandboxci-*"]
        docker_labels: ["miu.ci-net=1"]
        image_repos: ["catthehacker/ubuntu"]
        container_globs: ["act-*"]
        network_names: ["miu-ci"]
        paths: ["/srv/miu-data", "/srv/miu-releases", "/opt/miu", "/home/miu"]
      - name: infisical
        compose_projects: ["sandbox-infisical-office"]
```

On Caddy hosts, the scheduled pass reaps expired temporary stacks only
after keep-set mode is enabled. An explicit confirmed stack reap can still
remove eligible Caddy stacks.

Co-tenant entries take `tmp_globs`, `docker_labels` (`key` or `key=value`),
`image_repos`, `container_globs`, `network_names`, `compose_projects`,
`volume_globs`, `paths` and `build_cache: true`. A malformed or missing list
turns the dedicated-host rule off everywhere (preview, timer, one-time), so
anonymous volumes, dangling images, build cache and `/tmp` items are then kept
as unknown ownership. Any other invalid value refuses the run
(`cleanup_policy_invalid`).

- **Ownership (deny by default)**: an item is removed only when Sandbox owns
  it: a `deploy-src` entry or runtime artifact, a Docker object labelled with
  a Sandbox Compose project, or, on a dedicated host with readable
  declarations, an unlabelled anonymous volume, a dangling image, build cache
  or a `/tmp` child of the Sandbox user that matches no co-tenant. Everything
  else (an unlabelled named volume, a pulled image with no Sandbox label) is
  reported under `unknown` with its size and kept.
- **Keep-set**: kept regardless of age are items any container uses (running
  or stopped), registered hosted sites with their sources, configured images
  (read from their Compose files) and data volumes, active jobs, leases and
  reservations, items a process has open or uses as its working directory
  (every user's processes, read through `sudo -n find /proc/<pid>/{cwd,fd}`
  when permitted, otherwise only the Sandbox user's),
  items touched within the idle window, pinned items, co-tenant items, and
  checkouts whose Git state is uncommitted, unpushed or unverifiable.
- **Git state**: `deploy-src` checkouts have no Git remote. Sandbox pushes a
  commit to a local branch (`master`, or the immutable
  `sandbox-source-<sha>`) and resets a detached `HEAD` to it. A checkout is
  clean when `HEAD` is that materialized commit (a branch tip written by a
  push) and `git status --porcelain --untracked-files=normal` is empty; a
  commit on top of it is `unpushed`, a modified tracked file or an untracked
  (not ignored) file `uncommitted`, anything that cannot be read
  `unverifiable`. A checkout to which a job start pushed less than two hours ago
  and which that start has not used yet is `unverifiable` too. Git runs only for planned candidates, with repository
  hooks and fsmonitor disabled.
- **Idle dirty `deploy-src` checkouts (opt-in)**: remote jobs leave scratch
  output in their checkouts (`check-logs/`, archives, `deps/`, regenerated
  `vendor/composer/autoload_*.php`), which makes them `uncommitted` and kept
  forever. `reap_dirty_deploy_src_after` lets such a checkout go. It is off
  unless set, and a value under `24h` or one that is not a duration refuses
  the run. It applies only to an `uncommitted` checkout that is a direct
  child of `deploy-src` (not `deploy-src/hosts`, not a symlink), and only
  when its newest file time (`.git` ignored) is readable, not in the future,
  and older than both `idle_window` and `reap_dirty_deploy_src_after`.
  `uncommitted` already means `HEAD` is the materialized commit, with no
  stash and no local commit in the `HEAD` reflog. `unpushed` and
  `unverifiable` checkouts are always kept, and every other keep reason
  (pins, active jobs, containers, processes, leases, hosted sites) still
  applies. The rule is checked when the plan is made and again just before
  removal, so a commit, a stash, unreadable Git state or a recent file
  change in between keeps the checkout. The uncommitted files are deleted
  with it.
- **Finished-job workspaces (FR-012)**: a workspace whose every job finished
  longer ago than the finished-job threshold is retired with its own stack
  even if its directory was modified within the idle window; uncommitted,
  unpushed or unverifiable work, a pin, lease, a process using it, another
  project's container or an unfinished job keeps it.
- **Workspace stacks**: a workspace goes with every container, volume and
  network of the Compose projects it owns. They are listed again right before
  its removal, with every container bound to the checkout (the planned strays
  included); a pinned or co-tenant member (container globs, network names,
  Docker labels, Compose projects), a volume another container uses or a
  network with an outside endpoint keeps the whole workspace, in the preview
  and again before removal. The teardown is given exactly the members checked
  and runs every check (stack members and planned strays) before its first
  stop or remove: anything outside the set refuses the workspace
  (`unapproved_stack_member`) with nothing touched, and a keep-set request
  whose scope is missing or malformed refuses it (`invalid_teardown_scope`).
- **Workspace package volumes**: a standalone `sandbox-<workspace>_*node-modules`
  volume is removed only when its labels name it as its own Sandbox Compose
  project's volume, no container uses it, and no pin (`volume:<name>` or the
  name) or co-tenant declaration covers it, and it has been idle for the
  window: its creation time (required) and, when `sudo -n` can read it, its
  data directory's mtime. Under the host reclaim lock, the probe checks for
  containers and matching checkouts again. It also checks the volume's creation
  time, labels, mountpoint and any measured data mtime against the evidence
  supplied for removal. A replacement volume is kept as `changed`. A package
  volume whose workspace checkout is still on disk is never a standalone item
  (`owned_by_present_workspace`): only that workspace's scoped teardown
  removes it, once the workspace itself is approved and passes every check.
- **What a run removes**: idle checkouts (orphan, expired registry-only,
  released, finished-job and idle base checkouts) with their workspace volumes
  and stacks through the probe executor, expired runtime scratch, then on the
  host itself: idle orphan volumes, unused image tags (`docker image rm`, never
  `-f`), build cache above the cap, idle `/tmp` children, orphan hosted
  sources and the host-local orphans below.
- **Orphan hosted sources**: `deploy-src/hosts/<project>` is removed only when
  nothing refers to the project: no `runtime/hosts/<project>`, no lifetime
  record other than `reaped` (an invalid one keeps every project its name could
  belong to), no stack record or host state entry on this host, no
  `host-apply-<project>-*` lease, no lease on `hosts`, no container labelled
  with the project or using a path inside it (working directory or bind
  mount), no process holding it, no pin (`hosted_source:<path>`, the name or
  the path) or co-tenant path, and nothing in it changed within the idle
  window. Neither `deploy-src`, `hosts` nor the source may be a symlink, and
  its resolved path must sit directly under the resolved `deploy-src/hosts`.
  Under the project's source lock (`.sandbox/host-source-<project>.lock`, the
  lock `host apply` takes) the path, the mount table (`findmnt`, as `host
  destroy` reads it: nothing mounted at or below the source) and every
  reference (records, leases, containers, processes, pins) are checked again,
  and the source's device and inode are read; then it is removed by
  descriptor from the Sandbox home through `deploy-src`, `hosts` and the
  source, each opened with `O_NOFOLLOW` and nothing resolved again, so a
  directory swapped for a symlink fails instead of being followed, and only
  while the source is still that inode (`changed` otherwise). The walker checks
  the device, the mount table and the Linux mount ID at every directory below
  the Sandbox home. A mount anywhere along that path stops removal
  (`mount_inside_source`). Container-written files
  get one `sudo -n python3 -I` retry of that same walk (same components and
  inode), never a recursive `rm`. An idle `/tmp` child is removed the same
  way from its `/tmp` parent, only while it is the device and inode the plan
  recorded, never into a mount; an unreadable mount table stops the run. An unreadable mount table under the lock stops the run (`partial`). The build cache
  ignores the idle window: `docker buildx prune -f --max-used-space <cap>`
  (falling back to `docker builder prune -f --keep-storage <cap>`) trims least
  recently used cache; cache a running build holds stays and counts toward
  the cap. An unmeasured size never blocks removal; it is recorded as
  `unmeasured` and freed space comes from capacity before and after.
- **Host-local orphans**: four more kinds, each kept unless every rule
  below holds, idle for the window (newest mtime of the whole tree for a
  directory), unpinned (name, path or identity), outside every co-tenant
  `paths` and not open or used as a working directory by any process. A
  collector that cannot read its directory selects nothing.
  - `admission_lock:<path>`: a `deploy-src/.sandbox-admission-<digest>.lock`
    that is this user's regular file and whose digest no `deploy-src` entry
    hashes to. It is opened `O_NOFOLLOW` from `deploy-src` (itself opened
    `O_NOFOLLOW`) at the planned inode and locked with `flock(LOCK_EX |
    LOCK_NB)`; a lock someone holds is skipped as `active_lock`, never
    unlinked. Holding it, the name must still be that inode and no checkout
    may match; then it is unlinked from the parent descriptor.
  - `orphan_wp_dir:<path>`: a `runtime/wp-<instance>` directory whose
    instance `runtime/registry.json` does not list. An unreadable or corrupt
    registry, or an entry without an instance name, keeps every `wp-*`
    (`registry_unreadable`); a lease on the instance or a container (running
    or stopped) mounting or working in it keeps it. It is removed holding
    `runtime/registry.lock` without waiting (`registry_busy`), after every
    check is repeated under it.
  - `orphan_follow_work:<path>`: a `runtime/hosting/follow/work/<name>`
    without `follows/<name>.json`. An unreadable `follows/` keeps every work
    directory; a held `locks/<name>.state` or `.apply` keeps it, and so does a
    container reference. It is removed holding both of those locks, with the
    declaration checked absent again under them.
  - `expired_plan:<path>`: a `runtime/resource-plans/*.json` that is this
    user's regular file, not `in_progress`, and whose `expires_at` has passed
    (without a readable expiry: untouched for the longer of the idle window
    and 7 days). It is unlinked under the plan store's `.lock`, at the planned
    inode, never through a symlink.

  Directories go through the same descriptor walk as orphan hosted sources
  (mount table checked, planned inode only, one `sudo -n python3 -I` retry,
  never `rm`). Every removal is revalidated against fresh evidence first and
  logged as intent and outcome in the run's deletion manifest.
- **Missing safety evidence**: if the container engine, hosted-site records,
  job ledger, lease records, workspace ownership or index, the process table
  or the pin file cannot be read, no general pass removes anything and the
  record names what was missing (`refused`, `safety_evidence_missing`). The
  expired-hosted-target pass still runs first under its own rules.
- **Revalidation**: every item is checked again immediately before removal
  (attachment, pins, open files, Git state, ownership, idle time, evidence
  digest), with every safety source read again for that item: engine,
  hosted-site and lease records, pins, the process table (its `sudo -n` scan
  bounded by the time left in the run, at most 30 s) and, for an image tag,
  the hosted sites' Compose files. Checkouts go to the probe one at a time,
  each right after its own check. A changed or replaced item is skipped as
  `changed`; losing or failing to complete any safety source mid-apply stops
  the run (`partial`), never as a removal failure, and every later item is
  recorded as `stopped_<evidence>`. A probe answer that does not account for
  the submitted checkout (an error, no outcome, or an outcome row without the
  same integer `seq` and locator, a known status and a reason) stops the run the same way
  (`probe_indeterminate`): earlier outcomes are kept and no host-local item
  is removed. Every outcome goes to the run's deletion manifest.
- **Plans**: the probe plan a keep-set run makes is marked for the keep-set
  path only, and saved only when no safety evidence is missing. `resources
  cleanup --plan-id` refuses it (`plan_purpose_mismatch`), and a preview
  saves none at all.
- **Name globs**: `--exclude` and `resources.reclaim_exclude` protect nothing
  in keep-set mode. Run records 1 to 7 list under `keep_set.legacy_globs` the
  space each glob would have kept; pin what still matters.
- **Run record**: an additive `keep_set` block: policy, missing evidence,
  checkouts and host items kept by reason, unknown ownership (top 15), build
  cache (total, protected by reason, planned trim, excess), stopped and running
  container counts (reported, never removed), what was applied and a whole-disk
  `attribution`: used = attributed by category + unknown + unexplained, with
  net change shown apart from removal-attributed bytes. Image layers count
  once (the engine total). With `sudo -n` permitted it also measures
  `/var/lib/docker`, `/var/lib/containerd` (Docker 29's image and cache
  store), container logs, declared co-tenant `paths` and other users' homes;
  without it those are unexplained with "not readable without privilege".
  Home-directory leftovers are reported, never removed. These sizes come last:
  the run records its outcome and runs job retention first, then measures only in
  the time left before its bound. `/var/lib/docker` and its container logs share
  one walk. Root commands run under `timeout` inside `sudo`, because the run
  cannot stop a root process itself. A size that did not fit reads "measurement
  budget exhausted" or "measurement failed"; with no time left `attribution` is
  `{"error": "run_bound_exceeded"}`.

On the host, without the timer:

```sh
./sb resources routine --routine-preview [--json]
./sb resources routine --routine-apply-preview PLAN_ID --select-file approved.json --confirm
./sb resources pin NAME      # keep NAME out of every pass
./sb resources unpin NAME
./sb resources pins
```

`--routine-preview` plans and attributes exactly as a run would, removes
nothing, and writes `cleanup-routine/previews/<plan_id>.json` with every
removable item's identity (`worktree:<path>`, `container:<id>`,
`stack_volume:<name>`, `network:<id>`, `volume:<name>`, `image:<repo:tag>`,
`build_cache:trim`, `tmp:<path>`, `hosted_source:<path>`, `admission_lock:<path>`,
`orphan_wp_dir:<path>`, `orphan_follow_work:<path>`, `expired_plan:<path>`). A workspace row lists
its whole stack under `stack`; a workspace whose stack cannot be read or has a
pinned, co-tenant or shared member is not offered and is listed under
`summary.workspaces_kept`. With a
policy still in `legacy` mode it previews as `keep_set`; with no policy it
refuses (`cleanup_policy_absent`). When safety evidence is missing, the
preview reports what is missing with `plan_id: null` (status `incomplete`,
`safety_evidence_missing`) and writes no preview file, so nothing can be
approved from it. `--routine-apply-preview` removes only the
identities listed in `--select-file` (a JSON list or one per line) from that
preview within 24 hours: no other pass runs (not the hosted-target reaper),
every rule is applied again, an item whose evidence changed is skipped as
`changed`, and a workspace whose stack members (containers, volumes and
networks, as listed then and again now) are not all approved is skipped as
`incompletely_approved`; its teardown removes only the approved members. Pins live in
`cleanup-routine/pins.json` (0600) and match item names, paths or identities;
`build_cache` pins the whole cache.

### What needs a host runtime sync

`resources status|plan|cleanup` and `workspace release|ttl|reap` ship their probe
program over the connection on every call, so they work against a host running
an older Sandbox runtime. Only the host-executed control commands — `workspace
list|status|create|reset|destroy --remote` — run `sb` on the host and therefore
depend on its `sb-src` copy. Index reconciliation after a cleanup uses that same
command, which is why it degrades to `index_pending` rather than failing.
The cleanup routine is host-executed too: its enable, status and disable
handlers run in the control service and its timer runs the host's `sb-src`, so
it needs `sb remote service migrate <remote> --confirm` before first use and
after any routine fix.

## MCP parity

The explicit `resources` MCP group exposes:

- `resource_status`
- `resource_cleanup_plan`
- `resource_cleanup_apply`

These adapters use the same service and result envelope as the CLI.
`resource_status(deep=true)` returns the same additive attribution contract as
`status --deep`. `resource_status(fast=true)` and `resource_status(refresh=true)`
match `status --fast` and `status --refresh`; passing both is refused with
`invalid_mode`.
`resource_cleanup_apply` refuses missing confirmation before resolving a
provider.

## Remote host swap and memory operations

Feature 046 provides an authenticated, remote-only host memory and swap management surface.
It communicates strictly through the authenticated control service (using fixed wire actions
such as `host_memory_status`, `host_memory_plan`, `host_memory_apply`, `host_memory_disable`,
and `host_memory_history`) and **never falls back to SSH**.

### Inspect host swap and memory status

`swap-status` provides read-only observation of host memory capacity, swap area configuration,
ownership, freshness, and sustained-pressure history:

```sh
./sb resources swap-status --remote scaleway-sandbox --json
```

Status output validates the complete typed schema, composes attested fixed host history into
monitor freshness and pressure classifications, and reports only aggregate metrics.

### Controller-owned planning

Planning is completely read-only and controller-owned:

```sh
./sb resources swap-plan --remote scaleway-sandbox --json
./sb resources swap-plan --remote scaleway-sandbox --size-gib 8 --json
./sb resources swap-plan --remote scaleway-sandbox --operation disable --json
```

- **Valid size overrides**: Integer between 1 and 32 GiB (default: 4 GiB). Values outside `1..8`
  are rejected immediately with `invalid_size`.
- **Preflight and headroom enforcement**: The host must have strictly more available disk
  space than the requested swap size (`available <= required` is refused with `headroom_insufficient`).
- **Target binding**: The plan binds strictly to the probed `target_identity`, runtime revision,
  and observation digest. Plans carry a short expiration window (15 minutes).

### Protected apply and explicit confirmation

Mutating actions are protected and require explicit confirmation:

```sh
./sb resources swap-apply --remote scaleway-sandbox --plan-id PLAN_ID --confirm --json
```

- Invoking apply without `--confirm` refuses with `confirmation_required` without touching the host.
- Passing a plan targeting another host or expired plan refuses with `ownership_unknown` or `plan_expired`.
- **Replay rules**: Replaying the same `plan_id` or `operation_id` performs a durable ledger lookup
  and returns the recorded terminal outcome (`applied`, `already_current`, or `rollback_complete`)
  without duplicating remote mutations.
- **Concurrency & operation locks**: If another operation is active, or if a prior rollback failed
  partially, apply refuses with `operation_in_progress` or `rollback_incomplete`.

### Safe owned-only disable

`swap-disable` disables active swap and timer infrastructure safely:

```sh
./sb resources swap-disable --remote scaleway-sandbox --confirm --json
./sb resources swap-disable --remote scaleway-sandbox --plan-id PLAN_ID --confirm --json
```

- **Reverse teardown order**: `monitor_timer` -> `monitor_service` -> `monitor_helper` ->
  `swappiness_policy` -> `swap_unit` -> `swap_file`.
- **Preserved history**: Disabling swap removes owned units, policies, and files, but
  **strictly preserves** the aggregate telemetry history log (`/var/log/sandbox/host-memory.jsonl`).
- Unowned or foreign swap files and artifacts are never modified or removed.

### Bounded aggregate history

Review historical telemetry without accessing raw host logs:

```sh
./sb resources swap-history --remote scaleway-sandbox --limit 144 --json
./sb resources swap-history --remote scaleway-sandbox --since 2026-09-04T00:00:00Z --until 2026-09-05T00:00:00Z --json
```

- Query window supports ISO 8601 `--since` and `--until` parameters.
- `--limit` accepts values from 1 to 1000 (default: 288, representing 24 hours of 5-minute samples).

### Fixed paths and ownership proof

All managed artifacts live at fixed, non-configurable host paths:
- Swap file: `/swapfile` (mode `0600`, root:root, 1 link count, regular file)
- Systemd swap unit: `/etc/systemd/system/sandbox-swap.service`
- Swappiness configuration: `/etc/sysctl.d/99-sandbox-swappiness.conf` (swappiness=15)
- Monitor timer: `/etc/systemd/system/sandbox-host-memory-monitor.timer`
- Monitor service: `/etc/systemd/system/sandbox-host-memory-monitor.service`
- Monitor helper script: `/usr/local/bin/sandbox-host-memory-monitor.sh`
- Attestation log: `/var/log/sandbox/host-memory.jsonl`
- Operation receipt: `/var/lib/sandbox/host-memory/receipt.json`

An area is classified as `owned` only if all fixed files pass type, owner, permission, link-count,
and cryptographic receipt digest checks. Any missing, foreign, or drifted element marks
ownership as `unmanaged`, `partial`, or `drifted`, preventing automatic mutation.

### Rollback and fault recovery

If a fault occurs during apply:
- The system automatically triggers an owned-only reverse rollback of artifacts created during the run.
- If all prior state elements are verified restored, the operation returns `status="rollback_complete"`.
- If any element cannot be verified restored, the operation returns `status="rollback_incomplete"`
  and sets a persistent operation block, preventing any unrelated mutation until human review.
- Aggregate telemetry history and unowned files are strictly excluded from rollback removal.

### Normative outcomes and reason codes

Responses adhere to standard normative envelope formats with consistent exit codes:
- **Success / Idempotent**: `applied`, `already_current` (exit code 0).
- **Refused**: `confirmation_required`, `plan_not_found`, `plan_expired`, `operation_in_progress`,
  `rollback_incomplete`, `ownership_unknown`, `headroom_insufficient`, `invalid_size`, `remote_required` (exit code 1).
- **Terminal Rollback**: `rollback_complete` (exit code 0), `rollback_incomplete` (exit code 1).

### Privacy guarantees

Telemetry records and observation envelopes adhere to strict privacy rules:
- Only aggregate metrics are gathered: total, used, available memory and swap bytes, sample counts, and timestamps.
- **Strictly prohibited**: Process/container identity, PIDs, command lines, arguments, environment
  variables, credentials, and private paths are never collected or transmitted.

### Feature 047 read-only composition

Feature 047 (host observations and autonomous decisions) may consume only `HostMemoryStatusProjection`.
It receives read-only status and telemetry history projections; it is granted **no planning, provider,
repository, apply, rollback, or disable authority**.

### Exact scope plans and incomplete evidence

Ordinary `--scope cache` plans include only eligible images, build cache, and
positively idle download cache. They exclude containers, networks, volumes, and
worktrees. Download cache currently has no supported positive idle proof, so both
providers keep it `unverified` with `download_cache_idle_unverified`. Name, age and
size do not authorize removal. Old cache plans containing containers or networks
are skipped at apply time too.

Repeat `--resource-id <id>` on `resources plan --scope cache` or on scope cleanup
to select exact resource IDs. Every selected ID must be unique and present in the
fresh eligible plan or stored candidate list. A bad selection refuses without
consuming a stored plan. The stored plan preserves the caller's selection order;
apply keeps that order unless the caller supplies a new exact subset. Omitting the
selector retains the plan's candidate list. A singleton still requires ownership,
non-use evidence, target binding, expiry, confirmation and fresh revalidation.

A cleanup may also specify `--stop-at-available-bytes <integer>` together with
`--capacity-scope-id <exact-id>`. The ID must match the capacity observation or a
filesystem ID in deep attribution. Capacity is re-observed before each removal;
missing or changed scope evidence stops effects. Once the threshold is reached,
remaining selected items are skipped with `capacity_target_reached`, and that
intentional stop can complete successfully. Top-level host capacity describes
`/`; do not call it Docker capacity without an explicit filesystem binding.

Resource observations may carry additive `engine` review metadata: exact engine
ID, all image tags/digests, labels, creation identity, container Image ID and
allowlisted State fields, restart count and health status, volume driver/options,
and referencing container IDs including stopped containers. `references_complete`
is false unless container enumeration completed. `labels_redacted` identifies
credential-redacted labels/options, including auth keys, Basic/Bearer values,
recognized credential prefixes and private-key markers. No Env, command, health logs or raw inspect
blob is projected. Redacted or incomplete evidence cannot prove an absence claim.
Image inventory uses `docker image ls --all -q`. Metadata changes invalidate
candidate evidence digests. Volume deep measurements join on the same name plus
creation identity used for the resource ID; measurement does not grant deletion
authority. Filesystem observations preserve `container_data_root`, `device`, and
`mount_point` even when Docker shares the root filesystem. Engine breakdown paths
come from DockerRootDir rather than an assumed `/var/lib/docker`.

Categories with unmeasured sizes report `partial` even when metadata enumeration
succeeded. A partial cleanup has `ok=false`; a partial detached scan exits nonzero
while retaining its result event. Inline scan `ok` still indicates a usable
observation; inspect `status` and category coverage for completeness. Receipts
include signed `available_bytes_delta`; the existing nonnegative reclaim estimate
remains backward compatible. Failed read-only revalidation is
`skipped/revalidation_unavailable`, never confirmed absence or a deletion failure.
This includes a failed volume identity inspect immediately before removal.
Missing or malformed final capacity, including observation decoder exceptions,
makes the run `indeterminate` and retains and persists known item outcomes.
An unavailable between-item capacity observation skips remaining items and
persists outcomes already known. An unavailable initial observation refuses
before accepting the plan, leaving it available for a later attempt.
Missing removal receipts or removal exceptions produce an `indeterminate` item
with unknown observed bytes and consume the plan as indeterminate, preventing replay.
Known removals cannot be reported as successful completion without a final observation.

Normal deep scans retry incomplete directory caches; `--fast` stays cache-only.
This is a fresh bounded walk, not checkpoint resume. For a larger walk use
`resources status --deep --refresh --budget 1800 --detach
--request-id <stable-request-id> --json`. Retain the request identity and accepted
job ID and use the returned polling commands. A compatibility refusal with no job
ID precedes acceptance. Inspect `remote service status <name>` and its readiness
remedy. The supported reconcile path is `remote service migrate <name> --confirm`,
only with separate lifecycle authority. Overlapping `oldest_served` ranges do not
provide a controller downgrade serializer. These additive resource fields do not
change the durable job control protocol. Remote projections require the updated
runtime; controller-side plan selection does not install it.

### Repeatable remote cache cleanup

Start with a durable scan and save its returned job ID. Choose one request ID for
this scan and retain it for any acceptance recovery, rather than submitting a new
identity when a response is missing. Use the returned polling commands until the
job ends, then review its result and category coverage.

```sh
./sb resources status --remote <remote> --deep --refresh --budget 1800 \
  --detach --request-id <scan-request-id> --json
```

From fresh inventory, select the exact eligible resource IDs in the desired
removal order. Review the saved plan before applying it. The following example
stops when the chosen filesystem has 40 GiB available. Copy its exact capacity
scope ID from the observation, checking Docker's filesystem binding when needed.

```sh
./sb resources plan --remote <remote> --scope cache \
  --resource-id <first-id> --resource-id <second-id> --json
./sb resources cleanup --remote <remote> --plan-id <returned-plan-id> \
  --stop-at-available-bytes 42949672960 --capacity-scope-id <scope-id> \
  --confirm --json
```

An already exact singleton needs only one ID. Apply without selectors uses the
reviewed plan's IDs and order. Capacity changes from other processes mean this
threshold is a stop condition, not a promise of reclaimed bytes.

| Result | Next step |
|---|---|
| Accepted scan | Poll its returned job ID with `./sb job-status <job-id> --remote <remote> --json` and read bounded `job-output`. |
| Missing submission output | Read `./sb job-list --remote <remote> --project-dir . --json`, following `page.next_cursor` with `--cursor-job-id` as needed. Match the retained request ID before replaying it; poll the existing job if found. |
| Compatibility refusal before acceptance | Read `./sb remote service status <remote>`. Use its supported lifecycle remedy with the required authority, then retry. No job was accepted. |
| Partial or timed-out scan | Keep the partial evidence, inspect missing categories, then use a larger bounded scan budget. A retry starts a fresh walk. |
| Expired plan or changed resource evidence | Scan again and review a new exact plan. |
| Cleanup with unavailable evidence | Read persisted item outcomes, refresh evidence, and plan only what remains. An indeterminate plan cannot replay effects. |
| No eligible cache candidates | Inspect eligibility reasons. Containers, named volumes and other persistent data require their own reviewed scope and authority. |

The inventory projection fixes require an authorized runtime update before a
remote host can supply them. Do that once through the supported lifecycle and
verify the installed revision. Ordinary future cache cleanup then uses the
commands above; it does not require a new source patch or a broad Docker prune.
