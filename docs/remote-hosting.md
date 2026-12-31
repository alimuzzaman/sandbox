# Remote VPS hosting for sandbox instances

## Immutable OCI trust is a pure preflight

An optional project `hostingImages` declaration selects one machine-owned policy and
narrows its allowed persistent and one-shot application services. The project cannot
declare the authority ID, policy digest, release digest, repository, platform,
provenance, signature mode, or primary service. The primary service is a trusted
machine-topology constraint and must remain in the project's persistent selection.
Only the selected primary project descriptor may declare `hostingImages`. Global,
`sandbox.config.override.*`, and label-specific files cannot add or replace it.

The machine policy lives under `hosting.images.policies` in machine configuration. It
approves one canonical release-receipt payload digest, one intended-private GHCR
repository, one exact target-platform OCI image-manifest digest, its configuration
digest, provenance, platform, and bounded service topology. Verification returns an
immutable `VerifiedImagePlan`; invalid or substituted input returns only a stable safe
refusal. Projects without `hostingImages` keep their existing hosting behavior.
The machine provider issues a private authority token whose type and issuer are not
exported; callers cannot construct one through the public image-trust package.
Builder, workflow, invocation, materials, and build identities are lowercase SHA-256
digests. Source repository is canonical lowercase owner/repository, and source revision
is exact lowercase 40- or 64-hex. Free-form release metadata is not retained.

This decision proves equality to machine approval only. `private` is intent, not an
observed registry visibility result. Registry login is transport access, not trust.
Feature 049 does not prove registry availability, manifest/configuration byte
relationship, publisher identity, a signature, staging, a running container, remote
health, edge readiness, deployment, or production. Those require later authorized
observation and exact public evidence.

## Agent-aware source sync

Use the opt-in one-time path to transfer one credential-screened generation
without running `host apply` or restarting Compose:

```bash
./sb host sync --project-dir /path/to/site --environment production \
  --remote myvps --request-id edit-20260828-01 --json
```

For a bounded caller-owned watch loop, add `--watch --watch-seconds 3600`.
Capture is Git-relative and refuses the complete generation when tracked,
modified, untracked, or explicitly included input looks credential-like. The
remote replaces only sync-owned files atomically; it preserves Git metadata,
runtime state, and unknown files. The result reports `restarted: false`.

This is not promotion. A later `host apply --confirm` restores the committed
revision and performs the controlled Compose, route, and health workflow.

Disposable development workspaces also expose the relationship-owned `sync`
surface. It is off by default and always requires an explicit registered remote
and durable workspace ID:

```bash
./sb sync start --mode checkpoint --project-dir /path/to/project \
  --remote myvps --workspace-id ws_opaque --participant-id session-a --json
./sb sync once --checkpoint --project-dir /path/to/project \
  --remote myvps --workspace-id ws_opaque --request-id checkpoint-1 --json
./sb sync stop --project-dir /path/to/project \
  --remote myvps --workspace-id ws_opaque --json
```

`live` accepts non-blocking commit/event signals; `checkpoint` transfers only
on an explicit checkpoint; `off` never starts an automatic transfer. Stop keeps
accepted and pending generation state visible. It does not cancel jobs, delete a
workspace, revert source, or grant reset/takeover authority. An explicit apply
may reset synchronized uncommitted source to the committed revision.

Participants that resolve to the same durable project identity share one
ordered relationship. Symlink locators may share that identity. A fresh clone
or unresolved relocation is a different owner and is refused before source
transfer until the existing lifecycle adoption flow explicitly preserves the
durable identity. Ownership errors expose opaque IDs only, never checkout paths.
Immediately before staging a disposable-workspace generation, the source
transport rechecks the durable workspace ID and project identity through the
workspace controller. A mismatch returns `ownership_conflict` before any source
bytes are uploaded; CLI and MCP expose the same bounded code. Transfer also
requires a complete ready workspace record whose checkout locator and exact-tree
deployment receipt provide the canonical source binding; destroyed, incomplete,
unhealthy, ambiguous, or unbound records remain unavailable. The controller
also attests that both protected checkout directories still exist as real
directories at status time; stored locator digests alone are not acceptance.
Publication keeps the workspace operation lock while it binds every staging and
generation directory to an opened filesystem identity, validates the complete
tree, and atomically changes the `current` pointer. A renamed or cleanup entry
whose identity changes is refused. If the final validation fails after the
pointer change, the controller restores the exact prior pointer (or removes the
new pointer when there was no prior generation) before returning failure.

Lost acknowledgments reconcile with the original request identity. Remote
divergence is never adopted or overwritten automatically; `sync resolve
--resolution keep-local --confirm` clears the conflict gate and leaves sync off
so the next explicit request repeats normal ownership checks.

Generation-aware jobs pin the newest accepted generation before durable launch.
If a newer generation is pending, a new durable job queues against that generation
and follows any still-newer pending generation before launch. Parallel-
safe jobs may share only the same accepted `managed_read_only` projection. A job
that needs source writes must request `isolated_copy`, declare retained artifact
paths, and receives no authority to change the managed generation. Job acceptance
and status expose only the relationship ID, generation ID, and source-access
policy. Out-of-band source change records bounded divergence and blocks another
projection until the explicit sync resolution boundary runs.

## 1. What this is

`./sb remote` + `./sb deploy` let you run a sandbox instance on a VPS you already own
and manage, instead of on your local machine — reached over a public HTTPS control
endpoint by default, with Tailscale available as an explicit opt-in, and with the exact
same CLI/MCP surface as a local instance. This is a first-class capability
(`specs/014-remote-vps-hosting/`), grounded in a deeper feasibility study at
`docs/remote-hosting-prd.md` (read that doc's §0 for the resolved architecture
decisions this feature encodes).

**Not this**: a continuous file-sync daemon, an on-demand-power-managed VPS, or a
multi-tenant/shared-VPS story. See §5 for what's explicitly out of scope.

## Choose the remote workflow

Sandbox has four related remote capabilities with deliberately different purposes.
They may use the same VPS, but one is not an implicit substitute for another.

| Need | Use | What it does | Boundary |
|---|---|---|---|
| Put the current checkout on a VPS for an instance or preview | `./sb deploy --remote NAME` | Makes a one-way snapshot of the local source tree; `--ensure --expose` can boot and expose that sandbox instance. | It is not continuous sync or a production promotion. |
| Run a test, E2E run, matrix, or compatible CI remotely | `./sb test` / `exec` / `ci run --remote NAME` | Deploys the selected source revision to a named development workspace, then returns a durable job ID. | It is development execution, not a public-hosting command. |
| Inspect or control those remote jobs from an agent | The co-located `sandbox-NAME` MCP server | Reads durable job status/output and calls the same VPS-side operations without keeping SSH pipes open. | It is a control plane, not a source-sync or deployment mechanism. |
| Operate a declared public service | `./sb host plan` then `./sb host apply --confirm` | Applies a checked hosting manifest, health checks, Caddy/DNS policy, and declared secrets for an environment. | It is separately confirmation-gated and never inferred from a development deploy or job. |

Use `./sb host status --project-dir DIR --environment ENV --remote NAME --json`
for a read-only deployment snapshot. It reports the recorded deployed revision,
the configured service names, and bounded Compose state/health; if the remote
cannot be observed, the response keeps the revision metadata and returns an
explicit `health.state=unavailable` reason without mutating the host.

`./sb deploy` is project-scoped. The checkout selected by `--project-dir` is
the source of truth for the remote deploy repository and the instance it
ensures. The global `--instance` selector is rejected for this command rather
than silently ignored; use the intended project directory explicitly.

The remote-home preflight and Git push budget both default to 120 seconds. The
home is resolved once before any deploy-target mutation. For a large first-time transfer,
set a bounded value explicitly with `--deploy-timeout SECONDS` (1-3600). Remote
test/job submissions derive the same budget from their job deadline, retaining
a 120-second minimum and a 3600-second cap.

`sb host apply`, `sb host preview` and `sb deploy` inside a durable job
(`sb job-start --local --timeout SECONDS -- ./sb host apply ...`) derive the push
budget from the time that job has left when the push starts, up to 3600 seconds.
60 seconds of it, or a quarter when that is less, stay for the report, so a short
job gets a short push limit. With less than two seconds left nothing is sent, and the
error is `remote_push_no_time_left`. `sb host apply` checks this before its first change
on the server. A private target's route is closed before the push and may have to be opened again, so
each step starts only when its own time limit and 60 seconds for the reopening are left: more than 330 seconds for
the closure, 160 for each preparation step after it, and 60 for the push. If the time runs out after
the first change, or the push fails, a target that was already private first gets its route back (one that
had no route has none again), and then the rollback space is released. The route is
put back only while the installed one is still the one this apply wrote. A target that was public until now stays closed. `--deploy-timeout` still wins for `sb deploy`; without
it the remote-home preflight takes at most 120 seconds in a job too, less in a short one. Outside a job the push
budget is 120 seconds. A joined remote copies the source on the server and
keeps its own 300-second limit.

A push that takes longer than 15 seconds reports on stderr what Git has sent, at
doubling intervals, so an hour-long push prints about eight lines. JSON output on
stdout is unchanged. A push timeout has the code `remote_push_timeout`. The error
names the limit, what Git had sent and the option that raises the limit; with
`--json`, `sb host apply` also returns `detail.timeout_seconds` and `detail.sent`.
For `sb deploy` and `sb host preview`, inspect the remote deployment state before
replaying, because the final state is unknown. For `sb host apply` the push cannot change the
running site, so a failed or timed-out push closes the delivery as `failed`; the error says
that nothing changed on the site, and you can apply again. If it asks for an inspection instead, the
delivery stayed open: see [Retiring an attempt that left no
evidence](delivery-outcomes.md#retiring-an-attempt-that-left-no-evidence).

The first push of a project sends its full Git history. `sb run --remote NAME
--project-dir DIR -- COMMAND` sends only the current files, so use it for a test or
build that does not need a deploy. See [quick-run.md](quick-run.md).

Runtime source uploads used by confirmed `remote provision`, `remote up`, and
`remote service migrate` default to 300 seconds. Set their SSH upload budget
with `--upload-timeout SECONDS` (1-7200); the local package budget remains fixed
at 300 seconds. An upload timeout has unknown completion and is never retried
automatically.

After staging source, confirmed service migration refreshes the measured image
staging helper with the controller-validated exact 40-character source revision
before changing the service. Helper artifacts and manifests use an immutable
digest-and-revision directory identity and owner-only modes. Any unsafe owner,
mode, link count, digest, manifest, or revision refuses before service changes.

The controller requires a clean checkout, packages the exact validated Git object
(never live worktree bytes), and rechecks clean HEAD before first remote contact.
Only a changed or untracked `.specify/feature.json`, a note about the feature you
work on, is allowed; it is not uploaded.
The remote extracts into an owner-only same-filesystem staging directory, verifies
the archive receipt's exact source SHA, archive digest, and precomputed runtime-record
revision, then builds that complete tree as `$HOME/sandbox/releases/<runtime-revision>`
and flips `current` to it (see "Side-by-side releases" below). Failure flips `current`
back before the existing service is changed.

The controller first asks the remote to fetch the exact commit itself, read-only,
over anonymous HTTPS from the checkout's GitHub `origin` into a throwaway bare
repository inside the stage temporary (no credential helper, no prompt, HTTPS only). The remote
must produce the byte-identical uncompressed `git archive` the controller computed
locally (same SHA, same digest; checked across git 2.43 and 2.47). If the fetch or
the digest fails before publication, the controller uploads the archive as before; a
fetch that times out is reported like an upload timeout (inspect before retrying).
`SANDBOX_RUNTIME_SOURCE_FETCH=0` skips the fetch. A private repository needs a deploy
key or token on the remote, which this does not configure; it then always uploads. A failed rollback, restored-service restart, or backup cleanup is reported
as `remote_service_rollback_indeterminate`, never hidden as an ordinary install failure.
Fresh provisioning uses the same handoff and never clones or activates a
moving branch. The service unit and credential file are not changed until helper
refresh succeeds.

The provisioner removes group/other write permission from the existing Sandbox home
and `runtime` directory without removing read or execute permission (for example,
`0775` becomes `0755`). It then requires `runtime/helpers` and every helper authority
directory below it to be owned by the authenticated service user at mode `0700`.

If the managed remote branch has moved independently, deploy fails with the stable
`remote_branch_diverged` error code. Sandbox never force-pushes that branch. Inspect
the remote branch and explicitly reconcile it with the intended local source before
retrying; the refusal is reported separately from an SSH or unknown Git failure so a
caller does not blindly replay a conflicting deployment.

Each deploy resets the remote checkout to the pushed revision and removes only
untracked, non-ignored files before applying the current uncommitted layer. The
reset is supervised on the remote for 120 seconds with a 15-second termination
grace; the local SSH client allows that grace plus connection overhead. A reset
timeout leaves completion ambiguous, so inspect the remote deployment state
before replaying the same request.

Before remote workspace staging or durable test/job submission, Sandbox performs
a read-only Docker network-capacity admission at the shared exact-tree staging
seam. The probe must
observe the configured address pools and every user-defined network's IPAM
subnet, then report usable subnet capacity. Foreign and unattributed networks
reduce usable capacity just like Sandbox-owned networks; a raw network count or
filesystem free-space value is not evidence. Missing or partial probe data, and
pool exhaustion, allocation collisions, or ambiguous inventory fail before the
source tree is staged. The admission makes one bounded probe call; it does not
retry or delete networks automatically. A blocked admission can recover only
after a fresh complete probe proves usable capacity. The bounded refusal points
to the reviewed plan workflow (`./sb remote docker-pool NAME --json`);
operators must not remove Docker networks directly or treat disk capacity as a
network-capacity fix.

A check that gave no answer is reported apart from a shortage. When SSH or Docker timed
out, the probe failed, or the development-range store could not be read, the refusal
keeps the code `docker_network_capacity_unavailable` but says that Sandbox could not
check, and sets `retryable: true`. Nothing was submitted, so run the same command again.

A remote whose Docker daemon configures no address pools is refused as
`missing_pool_evidence` (missing evidence, not exhausted capacity), and the
refusal names the range remedy `./sb remote network-range propose <remote>`.
A `daemon.json` that exists but cannot be read is a different case: the probe
reports `docker_address_pools_unreadable`, and without a development range the
refusal is `probe_not_successful`, like any probe that could not run
(readiness reports it as `unknown`). A development range covers an unreadable
pool configuration as it covers an absent one. A UTF-8 byte-order mark is
accepted.

#### Docker-pool plan and digest (spec 063)

Configuring the daemon address pools restarts Docker, and with it every running
container on the remote, hosted sites included. Assigning a development range
(below) needs no restart and is the preferred fix. `./sb remote docker-pool
<remote> --json` only plans (status `planned`, exit 0). The plan lists:

- `hosted_targets`: every `project/environment` the controller's hosting
  inventory (`hosts.json`) records on that remote, sorted;
- `other_running_containers`: running containers outside those hosted Compose
  projects, which the restart also stops and restarts;
- `plan_digest`: 16 hex characters, the first 16 of
  `sha256(json([sorted targets, other count]))`;
- `no_restart_alternative`: the `network-range propose`/`assign` route.

Applying requires `--confirm --plan-digest <plan_digest>`; `--confirm` alone is
refused `docker_pool_plan_digest_required` before the remote is contacted. The
remote recounts under the pool lock, and again just before it activates the
new `daemon.json`, and refuses `docker_pool_plan_changed` (exit 2, zero
restarts, `daemon.json` and its backups untouched) when the digest no longer
matches, returning the new digest so the operator can re-read the plan.
Docker offers no fence on container starts, so a container started in the
moment between that last recount and the restart is not refused; recovery
restarts every container seen running at either recount. An
unreadable hosting inventory fails the plan and the apply closed.
`--recover-interrupted` restores a recorded transaction rather than a new plan
and stays digest-free.

#### Development ranges (spec 063)

A development range is an operator-assigned IPv4 range on one remote from
which Sandbox will carve one fixed subnet per created network, so capacity is
proven by Sandbox's own allocation table instead of Docker's built-in default
pools (which never count as capacity). The authoritative ranges and
allocations live on the remote under `$SANDBOX_HOME/runtime/network-ranges/`
(directory 0700, `state.json` 0600, writes under an exclusive flock).

```bash
./sb remote network-range propose <remote> [--json]   # read-only: first free /20 in 10.200.0.0/14
./sb remote network-range assign <remote> --cidr 10.200.0.0/20 [--subnet-prefix 26]           # plan only
./sb remote network-range assign <remote> --cidr 10.200.0.0/20 [--subnet-prefix 26] --confirm # record it
./sb remote network-range list <remote> [--json]      # ranges, allocations (bounded 256 rows / 64 KiB)
```

- `propose` and `list` never create remote state. `assign` without
  `--confirm` validates and plans; the range must be `/12`-`/24`, the subnet
  prefix `/24`-`/29`, and it is refused (`range_overlap` with a class) when it
  overlaps a Docker network, a host route, Docker's built-in default pools or
  `100.64.0.0/10`, or (`range_conflict`) another assigned range. A partial
  remote network inventory refuses with `range_inventory_unknown`; nothing is
  recorded.
- A confirmed `assign` needs an installed runtime whose control protocol
  serves ranges; otherwise it refuses `range_runtime_unsupported` with the
  `remote service migrate <remote> --confirm` remedy: ranges need control
  protocol 2, so a runtime installed before it must be migrated first.
- `remote provision` adds a best-effort `network_range` entry to its result: a
  proposal with the exact assign command when the remote has no range, never
  an assignment, and never a provision failure.
- Only `list` prints subnets.
- Admission is count-only. When the pool probe finds no configured pool or
  exhausted pools, it reads the range's counts (a read-only `stats` op that
  creates nothing) and admits when unallocated range capacity covers the run.
  Otherwise it refuses `docker_network_subnet_exhausted` with the allocation
  table (at most 32 rows: owner, workspace, age; never a subnet) and one
  `./sb workspace release <workspace> --remote <remote>` per workspace. Every
  other pool refusal stands unchanged.
- Allocation happens on the remote, in the runtime, just before a stack's
  first `up`: Sandbox reads the effective `docker compose config`, allocates
  one subnet per network the stack creates (by its project-scoped Docker
  name, all-or-nothing, under the store's flock), writes a `0600` override
  under `runtime/network-ranges/overrides/` and passes it last in every later
  Compose call for that instance. External networks and networks the project
  pins with its own IPAM are left alone (`outside_range`). Exhaustion at this
  point refuses before any network exists. A network-create collision with a
  network Sandbox did not observe refuses `range_network_collision`, never
  retried. Built-in stacks, generic Compose instances, detached wp-cli jobs,
  `introspect` and the MCP server's wp-cli fallback are all covered. A failed
  allocation during `apply` is a failed reconcile, so apply rolls back.
- Each instance's prepare, Compose run and release are serialized by a lock
  under the overrides directory: network-creating commands share it, a
  volume-removing `down` holds it exclusively through its release.
- Allocations belong to the instance (`instance:<name>`) and are attributed
  to its deployment root's workspace. Tearing the instance down with its
  volumes (`destroy`, data reset, uninstall) frees them. `workspace release`
  only marks the lease; the `workspace reap --confirm` that follows (or
  retention expiry) sweeps every instance no longer registered on the host:
  it removes that instance's networks, then frees its allocations. An
  instance allocated in the last ten minutes or with a Compose call in flight
  is skipped, and liveness and the instance's networks are read again under
  its lock before anything is removed. One whose network is still in use is
  kept, the reap reports `partial` (`range_networks_in_use`), and the next
  reap retries it. Without a readable registry the sweep releases nothing
  (`range_release_unavailable`). That pair is
  the remedy the exhaustion refusal prints, in `release_commands` and in the
  public admission refusal's `allocation_table`. A stack killed any other
  way keeps its subnets, attributed and counted, until one of those runs. A
  host with no range state runs none of this.
- On a host with assigned ranges, `host apply` and `host stack up` allocate
  IPv4 subnets for new hosted Compose networks and for temporary blue-green
  side networks. Compose applies each grant through its generated override.
  External networks, explicit IPAM, IPv6-only networks, and the live addresses
  of existing owned networks are preserved. A hosted network reuses its grant
  on reapply. If its recorded subnet conflicts with Docker inventory, or a
  different owner holds the Docker name, apply refuses with
  `range_network_collision`. Inspect the target and `remote network-range
  list` to resolve the conflict. An allocation refusal keeps the current
  runtime environment, Compose override, allocation and network in place.
- Hosted allocations appear as `owner_kind: hosted` in the range listing.
  Long Compose project names use a stable digest in allocation identifiers.
  Stack down, expiry reap and host destroy release grants after confirming the
  owned networks are gone. A fully removed blue-green side releases its own
  allocation separately.

The Docker-pool transaction also treats a client-side timeout as an unknown
outcome. The safe error omits the generated transaction command (including its
encoded program); inspect the remote receipt and running-container state before
considering any replay.

The Docker-pool plan reports measured capacity for the desired address pools:
`subnet_capacity_total`, `subnet_capacity_allocated`, and
`subnet_capacity` (usable). The measurement inspects user-defined network IPAM
with full IDs. If network inventory, IPAM, or allocation accounting is incomplete,
`subnet_capacity_status` is `partial` or `unavailable` and usable capacity is
`null`; the plan never substitutes the historical fixed pool total or a raw
network count. Treat that result as an evidence gap and keep the operation
fail-closed until a fresh complete probe is available.

At the transport boundary, a blocked admission is normalized to one bounded
error envelope. It always reports `ok: false`, `status: blocked`, one of the
stable capacity codes (`docker_network_capacity_unavailable`,
`docker_network_subnet_exhausted`, or `network_allocation_conflict`), and
`staging_started: false` / `network_allocation_started: false`; an unknown or
malformed code fails closed to `docker_network_capacity_unavailable`. Only the
validated remote name is exposed as target metadata. Capacity, evidence, and
recovery are reduced to their documented safe summaries; probe output, paths,
subnets, commands, SSH diagnostics, and exception details are not forwarded.
The CLI emits that envelope once with `--json` and exits 1, or prints the fixed
safe recovery line for human use and exits 1. Remote job and E2E submission
adapters preserve the same envelope, while `run_tests` additionally keeps its
`passed: false`, `summary: null`, `output: ""`, and resolved `mode` fields; no
job is accepted and no job ID is returned.

For command examples and operational boundaries, see
[`docs/remote-hosting-implementation.md`](remote-hosting-implementation.md). Durable
job recovery and retention are documented separately in
[`docs/remote-job-runtime.md`](remote-job-runtime.md).

## 2. The model in one sentence

**Co-location, not remote-control.** The MCP server, `sb`, `$SANDBOX_HOME`, Docker, and
all containers move onto the VPS together — you reach them through a SECOND, separately
registered MCP server (`sandbox-<remote-name>`), not by adding a `--remote` flag to your
existing local tools. By default that second MCP server is exposed as
`https://<control-host>` through Caddy, while the MCP process itself stays bound to
`127.0.0.1`. Your local `sandbox` MCP server and all your local instances are completely
unaffected.

## 3. First-time setup

```bash
./sb remote add myvps ssh://ubuntu@203.0.113.10
./sb remote provision myvps --control-host sandbox-control.example.com --confirm
```

Optionally annotate a remote with its provider in the machine-local, gitignored
`sandbox.local.yml` file:

```yaml
remotes:
  myvps:
    provider: hetzner
```

`provider` is an optional lowercase slug. `./sb remote list` shows that value, or
`unknown` when it is not set. It is descriptive metadata only: Sandbox never uses it to
infer transport, behavior, or billing. Edit it directly in the machine-local config when
the annotation changes.

Remote-list JSON also includes a safe `reachability` state (`reachable`, `timeout`,
`authentication_failed`, `dns_failed`, `connection_refused`, `network_unreachable`,
`unreachable`, or `probe_unavailable`) and bounded probe latency. The state is
diagnostic metadata only; SSH targets and probe output are never returned.

`./sb remote list --project-dir DIR` still lists every registered remote. It also
marks the remote that project selects through `runtime.remote` in its
`sandbox.config.json`: each JSON row gains `selected: true|false`, the envelope gains
`selection: {remote, source, registered}` (`source` is `project-default` when
`runtime.default` is `remote`, `project` when the remote is only named, and `none`
when the project names no remote), and text output prefixes the selected row with `*`.
Without `--project-dir` the output is unchanged.

`provision` defaults to Tailscale control, including in `--json`/non-interactive
mode. Use `--control https` to select public HTTPS. Interactive use defaults to
Tailscale when prompted. It is plan-first: omit
`--confirm` to inspect the selected transport without modifying the VPS.

Every confirmed provision creates an owner-only, secret-redacted journal under
`$SANDBOX_HOME/runtime/remote-provision/<name>/`. Its opaque ID is included in
the final JSON receipt. If the caller is interrupted before that receipt, the
next plan reports the last journal's ID and `in_progress` state, so operators
can inspect the local evidence before deciding whether a new provision attempt
is safe. Journals record milestones only; they never retain SSH targets,
bearer tokens, or raw remote output.

For HTTPS mode, `provision` SSHes in and, non-interactively, installs Docker CE +
compose plugin, Caddy, the `sb` runtime itself, the MCP server venv, and the `visit`
tools venv (Playwright + headless Chromium — needed server-side, since `visit` must
reach `localhost:<port>` and the VPS's own `.tst` proxy). It stages the current local
sandbox checkout onto the VPS rather than assuming the sandbox GitHub repo is
anonymously cloneable. It then starts the remote MCP server (streamable-HTTP, bound to
`127.0.0.1`, never `0.0.0.0`) and configures a Caddy virtual host that proxies
`https://<control-host>` to it.

For Tailscale mode, `provision` also installs Tailscale (joining the tailnet if
`TAILSCALE_AUTHKEY` is set in your shell environment before running provision —
otherwise it installs the package and you `tailscale up` on the VPS manually once, then
re-run provision). The remote MCP server binds to the VPS's Tailscale interface instead
of loopback.

The SSH user must be able to run `sudo` non-interactively for package installs. On a
fresh VPS, either provision as a sudo-capable user with NOPASSWD configured, or do a
one-time root bootstrap to grant that user package-install rights. HTTPS mode also needs
the `--control-host` DNS name to resolve to the VPS; Tailscale mode needs either
`TAILSCALE_AUTHKEY` or a one-time manual `tailscale up`.

Sandbox opportunistically reuses one authenticated OpenSSH connection for repeated
SSH and SCP calls to the same endpoint. The control socket lives under the local
Sandbox runtime with owner-only permissions, uses OpenSSH's endpoint hash rather
than a readable host/user name, and expires after 600 idle seconds. Commands remain
independent: each keeps its own timeout, exit status, output handling, and
confirmation gate. If local multiplexing state cannot be prepared, Sandbox makes
one ordinary SSH connection; it never replays a command after launch.
The shared process runner also rejects shell-like string commands, NUL-bearing arguments or
environment values, and invalid timeout bounds before a subprocess is launched.
Runtime health probes accept only HTTP(S) URLs and finite non-negative timeouts; unsupported
schemes and malformed probe inputs fail closed.

Runtime uploads and dirty-file deployment use one streamed archive/session where
possible. This avoids one SSH channel for every `mkdir` and `scp`; the control
master still provides safe opportunistic fallback when a socket disappears or
the host is unavailable. Long-lived MCP HTTP access uses the remote server's
HTTPS/Tailscale transport rather than an SSH tunnel; a tunnel would add
forwarding lifecycle without reducing ordinary command-shell latency.

Both archive paths omit macOS AppleDouble sidecars whose basename starts with
`._` (at any directory depth). The filter is deliberately basename-only:
ordinary dotfiles such as `.env` and `.gitignore` remain eligible, and transferred
files keep their local bytes. When sidecars are encountered, Sandbox reports only
a bounded count of skipped entries; it never prints their paths or contents.

Register the second MCP server through your client’s supported secret mechanism. The
remote bearer credential is never printed, returned in JSON, embedded in a command,
or copied into a service definition. It stays in Sandbox's owner-only local secret
store and is transferred to the remote only on standard input while the remote service
credential file is created. Your local `sandbox` MCP server registration is completely
untouched.

## 4. Deploying code

```bash
cd ~/some/plugin/project
./sb deploy --remote myvps --deploy-timeout 600
```

This is a **one-way, on-demand** push — never a continuous sync. Every deploy:

1. `git push`es your current `HEAD` to a deploy-target git repo on the VPS (works even
   for a branch never pushed to GitHub/origin — it's a direct git-to-git push over your
existing SSH connection).
2. Resets the VPS's working tree to that commit.
3. Applies your CURRENT uncommitted changes on top — both edits to tracked files and
   brand-new untracked files (excluding only `._*` AppleDouble sidecars by basename).
   This step REPLACES whatever a previous deploy applied; it never stacks. "Is my code
   live on the VPS" always has one answer: "as of my last `./sb deploy`."
4. Transfers the selected primary project descriptor (`sandbox.config.*` or
   `.wp-env.json`) even when the checkout keeps that file out of Git, so the remote can
   reproduce plugin mounts. Machine-only `sandbox.config.override.*` and secret files
   are never included by this exception.

Gitignored build artifacts are excluded by default. For a reviewed, bounded exception,
repeat `--include PATH` with a relative file or directory such as a generated Composer
`vendor/` tree:

```bash
./sb deploy --project-dir /path/to/plugin --remote myvps --ensure \
  --include vendor/
```

Sandbox expands the directory to regular files, rejects machine-local or secret-looking
paths (`.env*`, private-key files, `.git`, and `.sandbox`), and caps the transfer at
10,000 files/512 MiB. The JSON result reports the exact included relative files under
`included_paths`; the option is explicit and is never inferred from `.gitignore`.
When a WordPress project has `composer.json`, a git-ignored `vendor/`, and no
`--include vendor/`, deploy warns on stderr and lists `composer_vendor_not_staged` under
`advisories` in the result, because the plugin will usually fail to load its autoloader.

Before the remote instance is considered ready, `ensure` reconciles each instance's
published WordPress, database, and Mailpit ports against listeners already present on
the host. If a stale container or unrelated process owns a recorded port, Sandbox moves
the instance to a free trio and regenerates Compose before booting. This prevents a
partial `compose up` from leaving WordPress reachable while its WP-CLI database path is
broken.

There is no project-level config for this — you always pass `--remote <name>`
explicitly (unlike `plugin-check`'s slug, there's no single obviously-correct default
remote for a project, so no default is guessed).

### One-shot deploy + public instance

For agent workflows, use the one-shot form. It deploys the current working tree, boots or
refreshes the remote WordPress instance, activates the deployed plugin slug, configures a
public HTTPS hostname through Caddy, updates WordPress `home`/`siteurl`, and returns the
URL in the JSON result:

```bash
./sb deploy \
  --project-dir /path/to/plugin \
  --remote myvps \
  --ensure \
  --expose \
  --domain default-my-plugin.sandbox.example.com \
  --plugin-slug my-plugin \
  --json
```

If `--domain` is omitted, sandbox uses `<label>-<project-slug>.<base>`, where
`<base>` is `hosting.public_base_domain` from `$SANDBOX_HOME/sandbox.local.yml`.
There is no built-in base: when it is unset, `--expose` (and MCP
`remote_deploy`, which exposes by default) refuses before any remote write with
`public_base_domain_unconfigured`, unless `--domain` is given.
DNS for that hostname must already point at the VPS. In MCP, `remote_deploy(...)`
defaults to `ensure=true` and `expose=true`, so agents get the full remote instance and
public URL path unless they explicitly opt out.

WordPress apply uses the configured source and activation state for each declared
plugin slug, including paths such as `./plugins/my-plugin`. `--plugin-slug` selects
the slug for the ad-hoc root-plugin fallback when that slug is absent from the
resolved plugin map. An existing link to another source stays in place.

Remote `ensure` runs one bounded, non-multiplexed SSH liveness probe before source
deployment. If the probe fails, it returns `remote_unreachable` with the safe state
and `--local` recovery hint; no Git push, workspace staging, or remote instance
mutation starts.

When `--ensure` or `--expose` is requested, deploy first records the selected remote's
read-only instance inventory. If remote `ensure` fails before returning a usable instance,
Sandbox compares the post-failure inventory with that baseline and removes only one
uniquely new default instance. An unavailable or ambiguous inventory fails closed and
leaves the remote unchanged or reports cleanup as unverified; Sandbox never guesses which
pre-existing instance to delete.

### Recoverable delivery and exposure outcomes

Feature 054 adds a durable admission boundary to ordinary hosted apply. Use
the application checkout as the durable job's `--project-dir`, bind its full
application `HEAD`, and invoke the full absolute Sandbox executable as the
child:

```sh
/absolute/sandbox/sb job-start --local --project-dir /absolute/app \
  --source-commit FULLHEAD --request-id ORIGINAL --timeout 900 -- \
  /absolute/sandbox/sb host apply --project-dir /absolute/app \
  --remote registered-remote --environment staging --confirm --json
```

The existing recovery receipt must be committed and read back before source,
initializer, runtime, route, or generation effects. `host plan` only reports
`recovery_eligibility`; `requires_submission` is not admission. A direct
`host apply` with a request flag but no durable receipt, and older direct
callers, are unsupported and fenced with `recovery_context_required` before
effects. A valid authenticated target identity can remain usable with partial
optional telemetry; required resource policy is checked separately.

Inspect the original job with `job-status` and `job-output`, then query the
joined result with `./sb delivery inspect`. Its default is recorded-only;
`--observe` adds bounded current read-only evidence. It reports
`latest_attempt`, `latest_retained_complete_success`, and current observation
as separate values. A configured route, healthy container, accepted job, or
receipt-only result does not establish public or production success. The
application revision, Sandbox control revision, and installed controller
revision remain separate evidence. Ordinary hosted evidence stays partial when
the owner has no independently observed aggregate configuration digest, and
legacy authority never fabricates historical success. See [recoverable delivery outcomes](delivery-outcomes.md)
for selectors, retention, route proof, creation/incarnation, URL result, and
permanent guard limits. Feature 054 validation is pending; no source names or
local checks are a substitute for installed-controller or public acceptance.

Covered deploy/preview ensure calls also require the owner-created
`instance_creation_receipt_v1` relation bound to the exact project, label,
request, intent digest, instance, and incarnation before dependent URL or
exposure effects. A reused instance remains reused, and a lost response or
failed startup remains unknown/pending. A retained URL result is returned on
the same request without repeating `home`/`siteurl` writes; an incarnation
change stops further writes.

The early full-command trace is a separate diagnostic capability. Query it
from the original application/control project with the same absolute Sandbox
executable, controller, `SANDBOX_HOME`, and `--project-dir`; use
`--trace-id`, `--trace-request-id`, or the trace-plus-`--mutation-id` selector
described in [recoverable delivery outcomes](delivery-outcomes.md). Trace
queries are recorded-only by default and never create a job, replay a
deployment, or refresh history. Producer stage reports remain claims until
native job, activation, runtime, and route owners independently match their
exact identities. Capability/source and installed-controller verification is
still pending.

Host apply keeps bounded diagnostics at the SSH boundary. If a remote command times
out, the CLI reports the timeout and a redacted tail of any partial output instead of
discarding the captured stream; the remote command is not replayed automatically
because its final state is unknown. During the loopback health window (default 60
seconds, configurable via `healthcheck.deadline_seconds`), Sandbox verifies health
without streaming progress. A deadline above the job's stall limit (300 seconds by
default) can show `suspected_stalled` until the probe ends; no progress streaming is
added here.
Use the host logs command for the declared runtime, background, and initializer
services after a deployment:

```bash
./sb host logs --remote myvps --project-dir /path/to/site --environment production
```

Pass `--target PROJECT/ENVIRONMENT` or `--name SLUG` instead of a project directory for
a recorded target. A stack that only the server has on record, such as one a joined
remote deployed itself, is read from its containers there, so the `logs_cmd` that
`host stack list` prints works from any directory. `--service NAME` reads one service.

The command reads at most the requested tail for each service and redacts
credential-shaped values. Failed one-shot initializer output appears when Compose
retains that initializer's container. These diagnostics are not a substitute for
live-host acceptance or an unbounded log-follow mode.

#### Extra hostnames (`--alias`)

`--alias HOSTNAME` (repeatable) exposes the instance on additional hostnames
pointing at the same port — a CDN pull-zone origin, for example. It defaults to
the project's `sandbox.config.json` `aliases`, so declared aliases travel with
the project and do not have to be repeated on the command line. Aliases also
reach the instance's `WP_HOME`/`WP_SITEURL` so WordPress serves them as
themselves instead of redirecting to the primary domain; see **Aliases** in
`docs/sandbox-config-reference.md` for what that does and does not trust.

The primary `--domain` is routed first, so a bad alias never leaves the
instance unreachable on its own hostname. DNS for every hostname must already
point at the VPS.

Routes are per-hostname files on the remote, so changing `--domain` between
deploys leaves the old route serving. Deploy reports those as `stale_routes` in
its JSON and in the human output. `--prune-routes` deletes the ones that proxy
to this instance's port and are neither the current domain nor a declared
alias. It is opt-in: the inventory is read from the whole host, so a route may
belong to a checkout whose config this project cannot see.

### Generic Compose projects

The same command works for an explicit non-WordPress Compose project. Its
`sandbox.config.json` must declare `kind: "compose"`, the public Compose service,
the service's internal port, and a health path. `deploy --ensure` transfers the
working tree and runs the normal generic lifecycle on the remote; `--expose` routes
the resulting generic HTTP port through Caddy and returns the public URL. No plugin
activation or WordPress URL update is performed. `--plugin-slug` is WordPress-only and
is rejected for generic projects so an accidental flag cannot be silently ignored.

### Pro plugins on the remote host

Pro plugins are not project code — they are a machine-level catalog. Locally they
live in one store directory (`defaults.pro_plugins_home`, default
`~/Sites/plugins-pro`) and are registered slug -> path in the user-global catalog,
which is what makes every local instance list them on **Plugins -> Sandbox
On-Demand** without installing them.

`./sb deploy` mirrors that whole store to `<remote $SANDBOX_HOME>/plugins-pro` and
merges its slugs into the REMOTE user-global catalog, so **every** instance on that
host offers the same on-demand plugins. Run it on its own with:

```bash
./sb remote plugins myvps            # mirror now
./sb remote plugins myvps --dry-run  # what would go up, transfers nothing
./sb remote plugins myvps --force    # re-push even when nothing changed
./sb deploy --remote myvps --no-pro-plugins   # skip the mirror for this deploy
```

Behavior:

- Only directories carrying a WordPress `Plugin Name:` header are advertised; loose
  files and zips still ride along in the mirror, but never enter the catalog.
- The mirror is `rsync --archive --delete`: the remote store is a copy of the local
  store as of the last push, never a continuous sync. `.git/`, `node_modules/`,
  `.DS_Store`, `.idea/`, `.vscode/` are excluded.
- A content fingerprint is recorded per remote under
  `$SANDBOX_HOME/runtime/pro-plugins/<remote>.json`, so an unchanged re-push is a
  no-op and deploying stays fast.
- Catalog entries are written as bare paths, which resolve to **on-demand**: present
  on the On-Demand page, never auto-activated. A slug the host configured itself
  (an object entry, or a path outside the store) is reported as a conflict and left
  untouched. A slug removed from the local store is unregistered on the next push.
- Mirroring is fail-soft inside `deploy`: the project deploy still succeeds and the
  JSON result carries `pro_plugins.ok=false` with the reason.
- Licensing is unchanged — mirroring ships the code, not the keys (`./sb license`).

## 5. Using a remote instance

Once deployed, boot and use it exactly like a local project — but by running commands
directly on the VPS (SSH in, or via the second MCP server), not via a `--remote` flag on
your local `sb`/MCP tools:

```bash
ssh ubuntu@203.0.113.10 "cd \$SANDBOX_HOME/deploy-src/<project-slug> && ./sb ensure --project-dir ."
```

## Managed Compose hosts

Any Docker Compose project can carry a project-local `sandbox.hosting.yml`. It describes
a Compose web service, optional long-lived worker services, deployment policy,
primary hostname, aliases, redirects, and the required Cloudflare policy.

The `--environment` option may be omitted only when the manifest declares exactly one
environment. Manifests with multiple environments require an explicit declared name;
Sandbox does not infer a default environment. If a selection is missing or unknown,
validation lists a bounded, escaped set of the declared names so the choice can be
corrected without exposing manifest text as terminal control sequences.

For a read-only inventory of a multi-environment manifest, use the explicit
`--all` mode with `validate`:

```bash
./sb host validate --project-dir /path/to/site --all --json
```

The result contains one bounded validation document per declared environment and a
top-level `ok` value. It exits non-zero if any environment is invalid. `--all` cannot
be combined with `--environment` and is rejected for mutating or remote actions.

```bash
./sb host validate --project-dir /path/to/site
./sb host plan --project-dir /path/to/site --environment production --remote myvps

# Feature 054 fences host apply with recovery admission prerequisites. Direct host apply
# requires durable job context; prepare and run apply inside sb job-start:
./sb job-start --local --project-dir /path/to/site --request-id <req-id> --source-commit HEAD --timeout 900 -- \
  ./sb host apply --project-dir /path/to/site --environment production --remote myvps --confirm
# When the source root is a subfolder of its checkout, add --exact-project-dir so the job
# binds that folder, not the checkout above it (host plan prints the full command).

./sb host logs --project-dir /path/to/site --environment production --remote myvps --lines 200
```

`validate` is offline. `plan` is read-only and lists only the declared hostnames;
it never prunes unrelated DNS records.

For two refusals that `apply` is certain to make, `plan` exits 1 with `ok: false` and
lists them in `blockers` (`code` and `message`; a `blocker:` line in text, with any
`cause` in parentheses). Without a blocker the key is absent and the exit code is 0.
The blockers are:

- `origin_address_missing`: the remote has no recorded public IPv4 address. An IPv6
  address alone is refused too.
- `wildcard_certificate_unavailable`: a `cloudflare.dns: wildcard` target that cannot
  get or use the shared certificate, for example a front door that is not nginx, a zone
  missing from `tailnet_names.zones`, or a name with its own record. `cause` names which
  one, for example `acme_client_missing`. The message is fixed text and never contains a
  configured value such as the path of the ACME client.

A plan without blockers is not a promise: a shared zone coverage refusal
(`dns_coverage`, exit code 0), missing secrets, zone SSL mode, the front-door
preflight and provider-managed DNS records have their own fields. The plan also does not
check that each service has a health check, because an image can bring its own. `apply`
names such a service when it stops: `... did not become fully ready before deadline: web
running/no health check`. On a joined remote the server makes the plan, so it reports
blockers only after that server is migrated. There, read them with `--name ... --json` or
in the job's output; the text summary reports only the failed job and the end of its log.

Before `apply` contacts the remote, Sandbox
checks the local Git branch and clean-tree policy declared for the target environment.
`apply` is confirmation-gated: it then transfers the approved checkout, runs
Compose/init health checks, converges Caddy, and updates only declared DNS records.
Applies to one host serialize port allocation, hostname ownership, and final
commit/drop under a brief shared host state lock (reserve-then-release; see
`docs/decisions/0001-hosting-state-lock-reservation.md`), while long-running
build, Compose, health, edge, and DNS effects run under the per-target lock.
`apply` waits up to `--lock-wait` seconds (default 600, max
3600) for its locks before it fails with `operation_busy`. Give the wrapping
`job-start --timeout` room for the wait plus the apply itself.
Storage reclamation on the same host yields to an apply: while the Caddy
fragment, nginx edge or Docker pool lock is held, every reclaim (`resources
cleanup`, `workspace reap`, the storage monitor's automatic run and the
scheduled cleanup routine) refuses with `host_reclaim_busy` before deleting
anything. An apply does not wait for a reclaim that is already running. See
[Scheduled safe cleanup on a remote](resource-monitoring.md#scheduled-safe-cleanup-on-a-remote).
Sandbox records the requested source, staged source receipt, recorded revision, and
observed runtime revision separately. The staged receipt is saved before runtime
observation, and exact runtime/topology evidence is saved before edge verification.
An observation timeout therefore leaves explicit `runtime: unverified` evidence with a
bounded unavailable phase; an edge timeout leaves `runtime: ready` with `edge: pending`
instead of erasing the successful runtime convergence. A bounded partial observation is
also persisted as `runtime: unverified` with its completed/timeout phases before apply
fails. A later apply repairs only the
local record when every declared long-lived service and every declared revision key
exactly matches the requested revision, the full topology is healthy, and the saved
configuration digest matches. It does not recreate containers merely to repair that
record. Dirty-allowed deployments snapshot one bounded immutable tar artifact, hash that
artifact plus its deletion set, transfer those exact bytes, and persist only the digest.
Because that digest is not runtime-observable, dirty receipts never use commit-only
record reconciliation or edge-only replay. A clean staged `unverified` receipt is
observed and reconciled or refused; a dirty one is refused unless a real source change
requires full convergence. Missing observation alone never reruns Compose initializers.
Source receipts persist `source_state_identity_version: 2`. At the same revision/config,
legacy missing/unknown identity evidence and an unchanged known v2 dirty artifact refuse
before target reset regardless of runtime/edge phase. The refusal names the finite cause
(`historical_source_proof_unavailable` or `unchanged_dirty_source`) while retaining the
same public failure envelope. A different known v2 dirty artifact is a real source
change and takes full convergence. Only the historical unversioned v1 empty-overlay
digest is migrated as proven clean; changing a manifest from dirty-allowed to clean does
not rewrite other prior evidence.
Hosting bounds its source artifact to 4,096 files and 64 MiB. This is intentionally
narrower than public `sb deploy --include`, whose existing 10,000-file/512 MiB admission
contract is validated before any remote admission or mutation.
The Caddy fragment transaction holds one host-global lock, compares the desired and
installed fragment digests, and skips validation/reload when both the fragment and
aggregate import are unchanged. A real change runs separate 30-second validation,
reload, and active-service observation phases. Their sanitized phase/digest receipts
are appended to the mode-0600 apply log. Rollback restores the exact previous fragment
(or its previous absence) and records `rollback_complete`; any failed restore is
reported as `rollback_incomplete` rather than being presented as recovery.
`logs` reads a bounded snapshot from the hosted web service and declared background
services; it does not hold an SSH stream open. If a declared service is absent from
the deployed Compose configuration, the output includes a bounded `[missing service:
NAME]` diagnostic and still returns logs for the services that are present.
The reader masks recognized WP-CLI password prompts and echoed responses before
showing the tail. Container reads include an extra line of context. The apply
log reader checks the latest bounded block before selecting the requested lines.
If the beginning of a source's log was cut, the reader hides its first nonblank
line because it could be an answer to an earlier prompt.
Configure Cloudflare with `./sb connect cloudflare`, which
stores the token in `~/.zshrc.secrets` (owner-only and outside Git), and record the VPS
public address with `./sb remote set-origin myvps --ipv4 <address>` (or pass `--ipv4`/`--ipv6`
to `./sb remote add`). If another command holds the remote registry lock, `remote` actions
exit with `remote_registration_busy`; retry once that work finishes.

Permanent projects may declare public values plus required/generated secret mappings in
`sandbox.hosting.yml`. `./sb host secrets --project-dir /path --environment production`
reports names only; `--generate` creates declared generated values and `--set KEY`
stores a required value through a hidden prompt. `./sb host apply --generate` creates the
missing generated values too, also when the apply runs as a job on the server. A missing
required value still stops the apply.

### Infisical-backed Compose inputs

An environment can bind any number of its required source names to exact
[Infisical use profiles](secret-inspection.md#infisical-sources-over-tailscale).
For example, add this to the environment in `sandbox.hosting.yml`:

```yaml
secrets:
  required:
    APP_PASSWORD:
      source: APP_PASSWORD_SOURCE
      provider_profile: app-database
```

Declare the corresponding profile alongside the registered Infisical source
in the Sandbox project configuration:

```yaml
secrets:
  useProfiles:
    app-database:
      consumer: hosting
      source: database-item
      key: DATABASE_PASSWORD
      project: example-app
      environment: production
      destination: APP_PASSWORD
```

The profile names the exact Infisical key from `secrets.sources.database-item`.
The project, hosting environment, and Compose destination must match the
manifest. Set `deploy.require_clean: true` and use a reviewed Compose source
that is trusted to receive the value. The deployment owner registers the
provider credential on the server with `sb secrets credential-set`, using
`--project-dir` for the directory containing the hosting manifest or, for a
rendered stack, the original template on that server. The credential is bound
to that canonical directory. Review the configuration and place the credential
again when its authority changes. Use a controller release with hosting
profile support, which is included in the normal runtime revision digest.

#### Profiles of the machine that deploys

By default (`provider_scope: project`) the sources and use profiles come from the
folder that holds the manifest. That cannot work for a deployment that uses a new
checkout folder each time, because every folder would need its own credential.
Let such an environment use the profiles of the machine that runs the command:

```yaml
secrets:
  provider_scope: owner
  required:
    APP_PASSWORD:
      source: APP_PASSWORD_SOURCE
      provider_profile: app-database
```

Sandbox then reads `secrets.sources` and `secrets.useProfiles` only from the config
in that machine's own Sandbox home, `$SANDBOX_HOME/sandbox.config.json`. The
machine's owner writes that file and places each credential once, with
`sb secrets credential-set --project-dir "$SANDBOX_HOME"`. Each profile there must
also name the repository that may use it:

```json
"app-database": {
  "consumer": "hosting", "source": "app-database", "key": "DATABASE_PASSWORD",
  "project": "example-app", "environment": "production", "destination": "APP_PASSWORD",
  "repository": "github.com/example/app"
}
```

`repository` is the host and path of the checkout's `origin` remote, in lower case and
without `.git`. The SSH and HTTPS forms of one address are the same repository. Without
it, any checkout on the machine could claim the project name and receive its values.
Sandbox reads `origin` from the checkout's own `.git/config`, which a commit cannot
change. The `origin` must be one plain `https`, `http`, `ssh`, `git` or `user@host:path`
address. A checkout without one, with a folder or a `file://` address as its `origin`,
or with several addresses that differ, is refused. Git must also track the manifest: a
folder that Git ignores inside another project's checkout gets nothing.

The manifest only names a profile. It cannot define one or change its source, and the
profile still has to match the project, the environment and the destination. The two
scopes never fall back to each other. An older Sandbox ignores the setting, looks in
the checkout and refuses.

Every command that reads these items requires `--environment`, also when the manifest has
only one. Otherwise a branch could rename its environment to `production` and get the
production values. `sb host validate` reads no items and still works without it.

With `provider_scope: owner` these commands accept Infisical items too:

- `sb host image build-local`, and `sb host apply --local-images`. The build gets the
  values the same way as values from the personal file. They are redacted from the
  progress and from error messages.
- `sb host apply` and `sb host stack up` over direct SSH. The server's own Sandbox runs
  each logged command, receives the values on the SSH session's standard input, and
  redacts them before the apply log and before anything returns over SSH. Before any
  change, apply checks that the server's Sandbox can do this. If not, it returns
  `hosting_secret_output_unavailable`: update the server's Sandbox first. The server
  needs Python 3.12 or newer, as `python3.12` to `python3.14`, as `python3`, or in the
  virtual environment of its Sandbox.

The key store library is in Sandbox's own `.cli-venv`, not in every Python that can run
`sb`. `host plan`, `host secrets`, `host apply`, `host image build-local` and
`host stack up` start again there when they need it, before they change anything. The
first such command creates the folder and needs network access. `host follow apply` has
already recorded its attempt at that point, so it does not start again: the attempt fails
with the reason `credential_backend_unavailable`. A follow of a stack with such items needs
the library in the Python that `sb` picks.

`sb host validate` checks the declaration without reading the provider.
`sb host secrets` and plans use the broker to check availability and report
names and status. `sb host secrets --set` refuses a provider-backed source name.
Server-owner apply and stack up check provider access before reserving a
target, publishing source, generating local values, or starting a deployment.
An unknown or mismatched profile returns `hosting_secret_profile_denied`.
A denied, missing, empty, or unreachable item returns `hosting_secret_unavailable`
with a bounded reason code. Explicit provider bindings have no environment or
personal-file fallback. Source names without a provider binding use the usual
hosting resolution.

There is no separate limit on the number of bindings. Apply redacts every resolved
value from its output, and that filter holds at most 256 values, 64 KiB in one value
and 1 MiB in total.
Values from the personal file and values that `--generate` will create count too. An
environment with Infisical items that goes over any of these bounds returns
`hosting_secret_values_too_large` before apply or stack up reserves a target.
`sb host secrets --set` still works then, so you can store a shorter value.

Up to six items are read at the same time, and the first failure stops the ones that
have not started. An apply on
a joined server reads them twice: before it submits its job, and again in that job.
The second job gets only the time the first one has left, so both passes share one
deadline, 900 seconds by default. Keep `timeoutSeconds` of each source short
(default 10) when an environment has many items.

The broker keeps audit entries to names and status. The approved item goes to
the existing owner-only Compose environment file. Hosting uses the credential
backend already installed on the server. Use nonempty single-line
text without control characters, single quotes, or backslashes. Image
provisioning, Basic Auth, login capture, and value-mode fingerprints are outside
this contract. So are direct SSH apply and local images with the default
`provider_scope: project`. Interrupted provider-backed applies
cannot use personal-file-based receipt recovery. Their binding metadata records
that provider custody was involved, without recording provider values.

### Derived runtime values

A clean-tree deployment may derive non-secret runtime values from the exact source
selected by `host apply`:

```yaml
deploy:
  allowed_branches: [main]
  require_clean: true
  # Host apply refuses to start below this free-space floor (MiB). A bounded
  # rollback reserve is held separately while Compose runs.
  min_free_disk_mb: 1024
  derived_environment:
    APP_SOURCE_REVISION: pushed_commit_sha
```

`pushed_commit_sha` is the only provider. Sandbox resolves the full lowercase 40-hex
source SHA before transfer, pushes that literal commit, and returns the same value,
including for nested-source deployments; it never trusts a later `HEAD` read, caller
environment variables, or a secret. A clean-tree deployment checks the source again
after the push and aborts before reset or Compose if a local overlay appeared in the
meantime. Local overlays are transferred only when `require_clean` is explicitly false.
The mapping key cannot overlap `secrets.values`, `secrets.required`, or
`secrets.generated`. Plan output reports only the key, provider, and
`resolved_at_apply: true`. Successful apply evidence reports the selected commit and
the same mapping metadata, never the rendered environment or secret values. An invalid
push result fails before the remote checkout is reset or Compose is started.

Apply reports ready only when every primary and background service runs with the
pushed commit under each `pushed_commit_sha` key, so forward the key on each of
those services in your Compose file (for example
`APP_SOURCE_REVISION: ${APP_SOURCE_REVISION:?}`). A service that lacks it keeps
the target out of ready. Sandbox forwards the keys itself to the managed
`sandbox-login` gate (see [login-service.md](login-service.md)).

Use `compose.background_services` for declared long-lived workers that must be built,
recreated, and started with the web service. Keep one-shot migration/setup jobs in
`compose.init_services`; each service name must be unique across the three fields.

`compose.build` (default `true`) controls whether apply rebuilds images. Set it to
`false` for an environment whose image build does not fit the 900s deploy timeout: apply
then deploys config, secrets, and routing onto the image the remote already has, and
skips the explicit `init_services` build. This is a hard no-build contract: before any
Compose start or initializer mutation, apply requires every declared primary,
background, and init service to resolve to an explicit image that already exists on the
remote Docker engine. A missing service, omitted `image`, missing local image, malformed
Compose output, Compose model larger than the bounded 1 MiB preflight input, or timed-out
preflight refuses the apply. Every subsequent Compose `up`/`run` command carries
`--no-build`; there is no build or development fallback. New application code ships only
after those explicit images are produced separately.

For CPU-heavy application builds, produce those images on a faster Linux
controller and transfer them through Sandbox:

```bash
./sb host image build-local --project-dir /absolute/app \
  --environment development --revision 0123456789abcdef0123456789abcdef01234567 --json
./sb host image push-local --remote xcloud-london \
  --receipt /absolute/receipt.json --confirm --json
./sb host apply --project-dir /absolute/app --environment development \
  --remote xcloud-london --local-images sha256:<remote-receipt-digest> \
  --confirm --json
```

`build-local` requires a clean checkout, materializes that exact revision,
targets only `linux/amd64`, and stores owner-only archives plus a bounded
non-secret receipt under `$SANDBOX_HOME/runtime/hosting/local-images`. Approved
secret values remain private build inputs; receipts contain only their declared
bindings. Local rendering refuses service image references that change when
Docker client selection variables (`DOCKER_CONTEXT`, `DOCKER_HOST`,
`DOCKER_CONFIG`, `DOCKER_CERT_PATH`, `DOCKER_TLS_VERIFY`) are removed.
`push-local` holds the named registration lock from target resolution through
publication and passes that same target to the readiness gate before any
reservation, lock creation, or upload. Typed readiness refusals retain their
structured admission error. It validates each complete archive before loading
it and runs the configured remote storage-floor admission before its first remote write,
and holds a dedicated remote-engine lock while loading and publishing.
Receipt-bound apply takes that same engine-wide lock before delivery admission
or source staging and holds it through verification and runtime convergence.
The SSH connection owns the engine lock; the remote upload/load worker also
holds a load fence for its entire lifetime, inherited by its Docker child.
A new transfer or apply refuses as busy while an orphaned load holds that fence.
Disconnect or lock loss makes the outcome unknown. This engine-wide scope prevents a tag shared by two hosted environments
from changing between verification and Compose. Transfer skips only a fresh
exact configuration/platform/layer match and publishes an immutable remote
receipt bound to the registered machine and Docker daemon.
Digest-pinned external images are verified in place and never pulled.

The receipt records the builder engine's observed store ID separately from the
portable image ID extracted from the saved archive configuration. Classic-store
and unproven remotes still require the remote reference's Docker `.Id` to equal
that exact portable configuration ID (`image_id`); a tag, manifest digest, or
`builder_image_id` is refused. On a remote whose read-only probe proves the
Docker containerd image store (`driver-type`: `io.containerd.snapshotter.v1`),
`push-local` and `host apply --local-images` accept a `v2` artifact's
`manifest_digest` only after `bundle_identities()` (or the verified published
remote `v2` receipt) proves that manifest digest binds the recorded
configuration digest, layers, platform, and references. `builder_image_id` is
never accepted, and `v1` receipts remain `config_digest`-only. This supports
Docker 29 containerd-store builders and remotes without weakening classic or
unproven destination verification. An older controller (protocol `< 35`) that
attempts `host apply` from a remote `v2` receipt published on a containerd-store
remote fails closed in `read_receipt` with `local_images_receipt_invalid` and
requires upgrading to a protocol `35+` controller.

This remote receipt digest is the Linux-to-Mac handoff: the applying controller
does not need the archives. `--local-images` is valid only with
`compose.build: false`; apply re-reads the receipt and images, then renders
Compose remotely with the actual apply environment, files, and generated override
and verifies each service reference plus its exact image identity before Compose,
adds `--pull never`, and never falls back to a remote build. Transfer is staging
evidence, not deployment success. Interrupted transfer is unknown until a fresh
observation. One aggregate transfer deadline caps every observation, storage
admission, lease acquisition, daemon probe, upload, and publication. Expiry before
any remote write returns `local_images_transfer_timeout`; expiry after a possible
write returns `local_images_transfer_unknown`. Receipt target components must be
safe hosted slugs with the matching Compose namespace before path construction.
The controller accepts the publisher's bounded UTF-8 acknowledgement as binary
or text stdout. A lost connection, subprocess timeout, nonzero exit, or invalid
acknowledgement returns `local_images_receipt_publish_unknown` unless the aggregate
deadline has expired after a possible write, which returns
`local_images_transfer_unknown`. Unexpected client exceptions return
`local_images_transfer_unknown` in the nonzero `--json` envelope without exposing
exception text. Either result may follow successful receipt publication.
Do not infer that the receipt is absent. The controller publishes once and never
retries on its own. A caller-initiated retry of the same local receipt freshly
observes and skips exact remote images, then publishes a receipt with the new
verification timestamp; it does not resume a partial archive. Retained receipts
and lock files are not cleanup targets.
Environments declaring `hostingImages` use a separate signed
machine authority and cannot use this workflow.

Targeted/no-build Compose convergence is guarded by exact source identity, configuration
digest, topology, and health proof, and never runs migration/setup initializers. Host apply uses
an even narrower replay rule: an exact same-source `edge: pending` receipt resumes only
edge work with zero Compose/initializer calls. Missing or partial replay evidence refuses
instead of mutating runtime. A changed source always uses the full recreate path even
when a saved configuration digest happens to match. Unknown Compose health is reported as
`unverified`, never `ready`.

On a full recreate with `compose.build: true`, Sandbox builds every declared
`init_services` image before the first runtime `up`. After that `up`, it performs a
bounded, read-only initializer proof against the same Compose project: the service,
config hash, image ID, container labels, creation time, and terminal exit code must all
match the current apply. A successful dependency-owned initializer is not replayed; an
absent initializer is run once with `--pull never`. Failed, running, foreign, stale, or
ambiguous evidence refuses the apply instead of guessing or executing the job twice.
This proof is an ordinary hosting guard and does not replace the immutable activation
workflow.

File-backed Compose secrets are written on the host with owner-only permissions. Compose
does not remap the host file's UID, GID, or mode to a container `uid`/`gid`/`mode`
request. If the application declares a non-root `USER`, a real Linux disposable-host
canary must prove that the process can read each required secret before hosted rollout;
Sandbox does not silently widen permissions or run the application as root to hide a
UID mismatch. A failed canary remains a deployment blocker until the delivery contract
is made explicit.

For a deliberate cold or large build, set `compose.build_timeout_seconds` to a bounded
value from 60 through 7200 (default `900`). The value applies to the Compose `up` and
explicit `init_services` build operations; the final no-build restart and health probes
retain their own shorter limits. This keeps long builds observable and bounded instead
of silently using a fixed 15-minute cutoff. Optional `healthcheck.deadline_seconds`
(60-600, default 60) bounds only the healthcheck phase; because the suggested 900 s
durable job covers the whole apply including build and later phases, a slow build plus
a long deadline needs a larger job timeout.

Zero-downtime applies (`deploy.strategy`, default `auto`). When the target is
already serving, apply starts the new revision's stateless services beside the
running one as the side project `sandbox-hostside-<project>-<env>` on loopback port
P + 1000, health-checks it, moves the route's `127.0.0.1:P` upstream there through
the front-door adapter, recreates the base project while the side serves, moves the
route back, and removes the side. A side that fails its health check is removed and
the apply fails with `blue_green_side_unhealthy` while the old revision keeps
serving, untouched. List every database and other stateful server in
`deploy.blue_green.shared` (they stay single, in the base project, and skip the
pushed-revision check); services publishing their own host port (Mailpit) and the
login gate are shared automatically. A side-loaded service that mounts data
(a named volume or writable bind) must be listed in `deploy.blue_green.colored`
to say two copies may run on it. `deploy.strategy: in-place` restores the
plain recreate; `blue-green` refuses an ineligible apply instead of falling back.
Init services, a private target, a first apply, or an undeclared stateful service
mean `auto` recreates in place and prints why. Each shared service's container
joins the side network under its service name, at side start and again after the
base recreate; a container between exit and restart (a setup service under a
restart policy) is retried for about 30 seconds. One that still cannot join fails the
phase with exit 9 and a `blue-green: shared service <name> container <id> did not join
<network>: <Docker's error>` line. Design, limits and phases:
`docs/research/blue-green-stack-apply.md`.

Build context size. `host apply` ships the Git commit plus a capped overlay of
untracked, not-ignored files (4096 files / 64 MiB; over the cap the apply refuses), so
gitignored local directories such as `.pnpm-store`, `node_modules`, or `.next/cache`
never travel from the controller. The remote checkout is reset with `git clean -fd`
(no `-x`), so ignored directories written there by containers survive between applies
and Docker sends them as build context. Before the `build=true` image build, apply runs
a read-only probe over the remote source checkout and prints one
`build context warning: <dir>/ is N MB ...` line, in progress output and `apply.log`
(phase `compose_build`), for each top-level directory of 100 MB or more that the
project's `.dockerignore` does not exclude. Only top-level `.dockerignore` patterns are
evaluated, `.git` and symlinks are skipped, and the walk stops after 20 seconds
(sizes then read "at least"). The probe never deletes anything and never fails the
apply; fix a warning by adding the directory to `.dockerignore`.

Text-mode `host apply` reports source, Compose, initializer, and healthcheck progress as
the remote command runs. Compose output is streamed without changing the machine-readable
JSON contract and is appended to a mode-0600 remote log at the path returned as
`apply_log` in apply evidence. Read its bounded tail later with
`./sb host logs --remote NAME --apply-log --lines 1000`; timeout errors retain the
latest output tail rather than reducing a failed build to a bare timeout message. New
entries label each logged phase and record UTC start/finish times plus the remote exit
code. Older unlabelled entries are not upgraded into historical phase evidence. If the
protected log is absent or unreadable, the command reports that condition directly.

When a build, Compose up, or initializer phase (`initializer_build`, `compose_build`,
`compose_recreate`, `compose_converge`, `initializer_run`, `runtime_start`) exits 137
or -9 (SIGKILL), apply runs one read-only remote probe (30 s SSH budget, 25 s inner
`timeout`) and appends a `kill_classification=...` line to the error and an
`event=kill_classification` line to the apply log:

- `container_oom`: an exited/dead container of this deploy's Compose project reports `State.OOMKilled=true`, or the
  failed command's output tail mentions out-of-memory / OOM kill (BuildKit steps do
  not run as inspectable containers, so the tail is their only signal).
- `host_memory_pressure`: kernel OOM-killer lines in `journalctl -k --since -30min`,
  or in the last 300 `dmesg` lines when the journal is not readable. Both run without
  sudo; when neither is permitted the line reports `kernel_source=unavailable`.
- `process_killed`: no OOM evidence. Something else (an operator, a supervisor, a
  timeout wrapper) may have sent the signal.
- `classification_unavailable`: the probe itself failed or timed out. The original
  failure is still raised unchanged.

The line also carries `MemTotal`, `MemAvailable`, and `SwapFree` from `/proc/meminfo`
in kB. The probe reads no environment, config, or container arguments.

The apply controller runs where `sb` runs, often a laptop. On macOS, `host apply`
holds a `caffeinate -i -s` assertion for the whole apply so idle sleep cannot freeze it
between the remote phases and the deploy record. Lid-close sleep on battery cannot be
prevented. For that case, the read-only post-Compose readiness poll notices a wall-clock
jump the monotonic clock did not see and renews its budget, at most three times, instead
of reporting a finished remote apply as failed. Keep the machine awake and on power
during a deploy anyway: a controller frozen in an earlier phase still leaves the outcome
uncertain.

When the readiness poll still runs out, the runtime stays `unverified`, but the deploy
receipt is refreshed from the last complete observation (images, config digests,
topology, and the source revision only when it was observed exactly). That is the
evidence `host recover` reconciles against, so a slow-to-healthy deploy can be
recovered instead of refused as `partial_evidence`.

For a one-command, read-only failure explanation use
`./sb host diagnose --remote NAME --json`. It combines the recorded deployed revision,
manifest-declared services, profile-aware configured Compose services, running service
rows, per-service Compose state/health, free disk, image metadata, derived source-revision
checks for every declared long-lived service, and the protected apply-log path. A
single bounded remote observer collects configured services, runtime rows, and all
declared source-revision keys under one strict total deadline. It queries only those exact
allowlisted keys, never a container's full environment, and bounds service/key fan-out,
rows, bytes, phases, and receipt size. Each subprocess pipe is drained incrementally into
a fixed-size buffer, so an untrusted command cannot allocate unbounded captured output
before truncation. Completed phases and partial or unknown evidence
survive a later probe failure; diagnose does not open one SSH session per service/key. A
revision mismatch is retained only as `mismatch`; the arbitrary container value is never
saved or returned by status. Exact record reconciliation preserves the bounded service,
topology, health, source-key-state, and phase receipt rather than collapsing it to ready.
Git checkout-boundary probes also discard inherited `GIT_*` repository selectors. A
declared service missing from either Compose configuration or the running set is
topology drift and makes readiness `degraded`. Init jobs and undeclared dependency
services are excluded from this long-lived topology comparison. Missing remote evidence
is reported as
`unavailable` or `degraded`; the command never mutates the host or prints secrets.

To inspect one declared one-shot initializer without running it, add
`--initializer SERVICE` to `host diagnose`. The bounded result reports the current
initializer status and, for foreign evidence, a finite reason such as
`config_hash_label_mismatch`, `container_image_identity_mismatch`, or
`container_precedes_apply`. It returns no raw labels, image IDs, or environment values
and does not wait for a running container to finish. This read-only observation does not
reconcile old outcomes or authorize replay;
failed, stale, or foreign evidence continues to block another initializer run. Selecting
an initializer adds one separate bounded SSH observation to `host diagnose`.

An environment may also protect its public origin with Basic Auth:

```yaml
basic_auth:
  username: operator
  password_secret: MY_SITE_BASIC_AUTH_PASSWORD
  bypass_ips:
    - 203.0.113.42
  bypass_paths:
    - /healthz
  bypass_routes:
    - path: /api/oauth2/token
      methods: [POST]
    - path_template: /api/v1/orgs/{orgId}/projects
      methods: [GET, POST]
```

## nginx front door

By default Sandbox installs Caddy on a remote and Caddy owns public 80/443. A server
that already runs nginx for something else (a control panel such as xCloud, or other
sites) cannot also run that Caddy. For such a server, select the opt-in `nginx` front
door when you register it:

```sh
./sb remote add xcloud-london alim@203.0.113.10 --front-door nginx
./sb remote provision xcloud-london --control https --control-host mcp.example.com --confirm
```

The mode is recorded once in the remote registration (`front_door: nginx`).
Unrecorded means `caddy`, so existing remotes are unchanged. `sb remote add --front-door`
refuses to switch a remote that already holds `sb host` entries or a provisioned HTTPS
control route (`front_door_switch_refused`). It also refuses `nginx` where Sandbox's own
Caddy is active or has routes (`front_door_caddy_present`). Provisioning a `caddy` remote
with HTTPS control now names a foreign listener on 80/443 and suggests `--front-door nginx`
(`front_door_foreign_listener`) instead of failing later.

**Ownership.** Sandbox writes only `/etc/nginx/conf.d/sandbox-<name>.conf` (root, mode
0600) plus its certificates under `/etc/sandbox-edge/certs/<name>/` and certbot lineages
named `sandbox-<name>`. It never edits `nginx.conf`, never touches a panel's files and
never declares `default_server`. Every Sandbox server block carries a `$host` guard that
returns 444 for undeclared hosts, so a Sandbox file can never become the implicit default
site. Each change takes the host-wide lock `/run/lock/sandbox-edge-nginx.lock`, installs
the file, runs `nginx -t`, reloads, and curls the route marker
`/.well-known/sandbox-edge-route` through 127.0.0.1. Any failure restores the previous
file (or removes the new one) and reloads again.

A route read back (the previous route a rollback puts back, the strict reads of private
closure) travels as hex with its SHA-256 (`sandbox/hosting/front_door/exact_read.py`),
on both front doors. The server-local owner channel redacts process output, and a
route read as text came back with `proxy_pass [REDACTION_FAILED]`, so a rollback
reinstalled a route `nginx -t` rejected. A read whose bytes do not match refuses
(`front_door_read_failed` / `route state unknown`) instead of returning altered text.

**Preflight.** Before anything changes, `sb host plan/apply` and provision probe the
remote and refuse with `front_door_nginx_missing`, `front_door_nginx_inactive`,
`front_door_include_missing` (nginx.conf does not include `conf.d/*.conf`),
`front_door_nginx_invalid` (the existing config already fails `nginx -t`),
`front_door_nginx_dump_failed` (`nginx -T` failed, so includes and hostname
conflicts are unknown and `includes_conf_d` is null in status),
`front_door_caddy_present`, or `front_door_hostname_conflict`. A conflict is any
`server_name` in another file (exact, wildcard either way, `.example.com`, or regex) that
covers a declared hostname. The refusal names the file and whether a panel or another
Sandbox route owns it.

**TLS.** The same manifest rules apply. `proxied: true` with `tls: origin-ca` issues a
Cloudflare Origin CA certificate. `proxied: false` with `tls: acme` first installs a
port-80-only route serving `/var/lib/sandbox-edge/acme`, then issues a certificate with
`certbot --webroot` (certbot is installed if missing). A deploy hook
(`/etc/letsencrypt/renewal-hooks/deploy/sandbox-edge-nginx.sh`) runs `nginx -t` and
reloads on renewal, and `certbot.timer` is enabled. Wildcards still require `proxied`.

**Basic Auth.** The incumbent nginx workers often run as a panel user. An htpasswd file
would have to be readable by that user, so Sandbox does not write one. The credential
check is instead a `map $http_authorization` inside the root-only 0600 route file, which
nginx's root master reads at load time. Bypass IPs use the TCP peer (`$realip_remote_addr`
when the realip module is present) and accept `CF-Connecting-IP` only from Cloudflare
ranges. Bypass paths and routes match `METHOD:path` exactly like the Caddy renderer.
`Authorization` is stripped before the app only on requests that were authenticated.
Robots deny, redirect aliases (308 preserving the path), HTTP to HTTPS, WebSocket upgrade,
unbuffered streaming, unlimited body size and 3600s timeouts match the Caddy route.

**Inspect and remove.**

```sh
./sb remote edge xcloud-london            # routes, loaded state, certificates, conflicts
./sb remote edge xcloud-london --json
./sb remote edge xcloud-london --remove-route host-<project>-<env> --confirm
```

`sb doctor` adds front-door rows for each registered remote (nginx active, config valid, Sandbox routes loaded,
certificates expired, or with fewer than 25 days left, which means renewal at 30 days did not happen), and `sb remote domains`
lists nginx routes.

The remote MCP check connects directly, without an ambient proxy. If its HTTPS
control hostname no longer resolves and a valid origin IPv4 is recorded, it
uses that address while verifying TLS for the original hostname. Restore the
DNS record; the fallback does not follow redirects. With no recorded origin,
`host apply` and `host plan` name the control host that does not resolve, and the plan's
recovery check has the code `control_dns_record_missing`.

Moving every site from one remote to another: [server-migration.md](server-migration.md).

### Shared zone coverage

Status: partly built. `sb remote coverage` can plan, enable and show one zone on an nginx remote, and hosted targets can use an enabled zone. Disable, repair, certificate renewal, fallback removal and releasing a dependent are not available yet. Do not enable coverage on a real zone until they are.

When a target is hosted under an active covered zone:
- The target binds as a dependent in the remote's coverage store.
- No individual DNS record is created on Cloudflare for the target hostname; traffic resolves via the shared `*.<zone>` record.
- Destroying a target (`sb host destroy`) drops the target's web service and nginx routes, releasing the store dependent, but leaves the shared `*.<zone>` record and the fallback catch-all configuration file intact.

With a zone enabled, a new single-route proxied target at an eligible first-level name makes no DNS change and uses the shared record. Verification reaches the public edge using a fresh label under the zone, so a cached "does not exist" answer for the target's name cannot fail delivery; `host status` reports origin, public edge and resolver results separately. A name with its own TXT, address or delegation record, or a record below it, is not eligible, nor is a target with aliases or one delivered through image activation: apply refuses, and `cloudflare.dns: exact` in the manifest selects a managed record instead. Each target keeps its own origin certificate.

In a zone with coverage, apply refuses to overwrite an address record that changed since Sandbox wrote it (`managed_record_drift`), unless `--allow-record-overwrite` is passed, and always refuses to overwrite a record Sandbox never wrote (`record_not_owned`). Other zones keep today's behaviour.

#### Target DNS Mode (`cloudflare.dns`)

In `sandbox.hosting.yml`, environments can configure the DNS mode under `cloudflare:`:

```yaml
cloudflare:
  proxied: true
  tls: origin-ca
  ssl_mode: strict
  dns: auto # auto (default) | exact | wildcard
```

Omit `dns` for the default, or set it to `auto`, `exact` or `wildcard`; an explicit `null` is invalid.

- `auto` (default): Uses shared zone coverage whenever the remote has an nginx front door with an active covered zone matching the target hostname. If no zone covers the target or the remote uses Caddy, it falls back to creating an exact DNS record.
- `exact`: Forces creation of an individual DNS record on Cloudflare. Required when:
  - The hostname is an apex domain (e.g. `example.com`).
  - The hostname is a multi-level subdomain with no covering parent zone.
  - The target declares multiple routes (`routes` has > 1 entry).
  - Using image activation (`host image ...`).
  - The operator explicitly wants a dedicated per-target DNS record.
- `wildcard`: DNS-only ACME targets (`proxied: false`, `tls: acme`) on an nginx front
  door share one record and one certificate per zone; see the next section.

#### DNS-only wildcard hosting (`cloudflare.dns: wildcard`)

For a busy zone of short-lived DNS-only stacks, where per-name records fill the zone's
record quota and per-target certificates use up Let's Encrypt's weekly limit:

```yaml
cloudflare:
  proxied: false
  tls: acme
  dns: wildcard
```

Every host name (primary and aliases, any number of routes) must be `<label>.<zone>` of
one Cloudflare zone, and the zone must be listed in `tailnet_names.zones` in
`sandbox.local.yml`: the certificate is issued with that block's DNS-01 token and pinned
`lego`. Before any source or runtime change, apply refuses when:

- the front door is not nginx (`front_door_capability_unavailable`), or the target uses
  image activation or a private login service;
- the zone is not a Cloudflare zone apex the hosting token can manage;
- a host name has any record the target did not create, or names exist below it: by RFC
  4592 the wildcard would not answer for it (`wildcard_name_ineligible`). Names under
  `cloudflare.external_dns` are skipped (see that section below);
- `*.<zone>` holds anything but exactly one DNS-only row per origin address family: a
  proxied row, another address, a second row, a CNAME, or an AAAA when the remote has no
  IPv6 (`wildcard_dns_conflict`). Sandbox never rewrites this record.

Apply then:

1. makes sure the remote has a current `*.<zone>` certificate in
   `/etc/sandbox-edge/certs/wildcard-<zone>/`. The key is generated once on the remote
   (root 0600, never copied off it). With fewer than 30 days left, or none, the
   controller obtains a chain with a DNS-01 challenge (retrying while another issuance
   holds the broker), and the remote installs it under the edge lock only if it matches
   the key, with bounded `nginx -t` and reload. On failure the previous chain comes back,
   or with none the new one is removed. The challenge's TXT record needs one free slot
   in the zone's record quota;
2. reads `*.<zone>` again and creates the missing row (only now, so a failed issuance
   leaves no zone-wide record; a failure after this step keeps it, since it is shared
   and never removed);
3. serves the route with the shared certificate; it writes no per-name record and asks
   certbot for nothing;
4. after verification, deletes the per-name records this target created under an
   earlier `exact` or `auto` apply. A record is deleted only when the target created
   it, it still holds exactly what Sandbox wrote, and no other target on this controller
   saved it, and a name is retired only when all its saved rows qualify (AAAA first),
   so no name is left with an address of one family only; every other row stays in
   state for `host destroy`. A recovered edge keeps the rows for the next apply.
   Records at a `cloudflare.external_dns` name are never retired.

The shared record and certificate belong to the remote, not to a target: destroy and the
reaper remove only the target's route and its own certificate directory, and
`sb remote edge --remove-route wildcard-<zone>` is refused. The wildcard row is
zone-wide production DNS: Sandbox creates it once and never removes it. The certificate
renews when any wildcard target on the zone is applied within 30 days of expiry, and the
remote's cleanup routine (`sb resources routine`) renews every due shared certificate on
the host each run, before its reclaim pass, when at least 20 minutes of its bound remain.
That pass never touches DNS, uses the host's own `tailnet_names` block and broker, leaves
a busy broker for the next run, and records each zone as `current`, `renewed` or `failed`
under `wildcard_renewal` in the run record. `sb remote edge` still reports an overdue
certificate like any other. A target's old
certbot certificate is left until the target is destroyed. Spec 070 zone coverage is not
used for these targets.

#### Hostnames with DNS managed elsewhere (`cloudflare.external_dns`)

When another system owns a hostname's DNS (for example a DNS-only CNAME to a CDN or
Cloudflare-for-SaaS edge that proxies back to the Sandbox origin with the `Host` header
kept), list it under `cloudflare.external_dns`:

```yaml
cloudflare:
  proxied: false
  tls: acme
  external_dns:
    - wp-demo.example.test      # must be host.primary or a host.aliases hostname
```

For each listed name:

- `host apply` never creates, updates, adopts or deletes its DNS records and skips the
  conflicting-CNAME and drift checks for it. The nginx route, the ACME certificate (the
  HTTP-01 challenge must still reach the origin through the external DNS) and the health
  check work as for any other route.
- Zone coverage ignores it: it is never a shared-coverage name, and a target whose every
  name is external makes no coverage decision at all.
- The target's state records it under `dns_external` before any effect. `host destroy`
  (and `host stack down`, and the lifetime reaper) never deletes, edits or restores a
  record at that name, including an address record an earlier apply wrote before the
  name became external. A record Sandbox owned that is already gone fails neither apply
  nor destroy.
- `host plan`, `host validate` and `host apply` name it (`external_dns` in JSON; a
  "DNS managed outside Sandbox" line in text), and `host destroy` lists it as left
  untouched.
- With `cloudflare.dns: wildcard` the name still sits under the zone and is served
  with the shared wildcard certificate, but the wildcard preflight skips it: records
  at the name and names below it (for example a Cloudflare-for-SaaS custom hostname's
  CNAME, `_acme-challenge` and `_cf-custom-hostname` records) do not refuse the apply,
  and the switch to the wildcard never retires a record this target wrote there.
  The wildcard is no fallback for that name: if its own records go while names below
  it remain, the wildcard still does not answer for it, and Sandbox does not check.

Every other name keeps the usual rules: wildcard routes, drift and ownership checks, and
the conflicting-CNAME refusal still apply to it. Validation refuses an entry that is not a
declared route hostname, a wildcard, a duplicate, a non-list value, `proxied: true`
(proxied hosting relies on the proxied record Sandbox writes for its Origin CA and strict
SSL) and `share.private` (Sandbox cannot check what fronts an external name, so it cannot
promise no cache keeps serving it). Stack templates may use placeholders in the entries,
for example `- wp-{slug}.example.test`.

#### Overwriting Drifted DNS Records (`--allow-record-overwrite`)

When applying host configuration (`sb host apply`), if an existing DNS record on Cloudflare differs from the target's desired IP or was created outside Sandbox, apply refuses by default (`managed_record_drift` or `record_not_owned`). Passing `--allow-record-overwrite` permits updating/overwriting the drifted record. The override applies only to a record already owned by the target. Covered exact-record recovery uses the recorded intent and refuses managed drift; it does not accept an overwrite override. Redirect CNAME updates follow the same ownership check.

Destroy removes the target state before releasing its shared-coverage dependent. A failed release is reported as `coverage_release: unknown` and leaves a `coverage_release_pending` entry in host state with the target key and zones. This entry is prepared before teardown, so after interruption it does not by itself prove that target removal completed. Destroy does not automatically retry release from that entry after the target state is gone; inspect the retained claim and target state before resolving it.

When a target moves between shared zones or from shared coverage to exact DNS, a successful apply releases obsolete dependent claims while keeping the currently used shared zone bound. Each uncertain release is retained for a later retry and the apply reports `coverage_binding: unknown`. A failed apply or a delivery with incomplete public-edge evidence does not release old claims; when obsolete claims remain, an incomplete delivery reports `coverage_binding: unknown` while retaining them. Older single-zone pending markers remain readable; multiple pending zones are stored together.

For a shared-coverage apply, the fresh-label edge verification connects directly to the resolved edge address, bypassing ambient HTTPS proxies. JSON output includes the observed origin, public-edge and resolver evidence under `edge.evidence`; text status reports each result separately. If the fresh verification label does not resolve, apply can finish with the runtime ready while public-edge evidence is `unverified` and the delivery remains incomplete.

Enabling installs one error-only nginx route, `/etc/nginx/conf.d/sandbox-coverage-<zone>.conf`, with its own wildcard origin certificate, checks it at the origin, then publishes a proxied `*.<zone>` record and checks it through the public edge. Names under the zone with no site get a generic 404 marked `noindex`, including multi-level names that reach the server.

Limits:

- A controller paused between its ownership check and a write can still make that one write after losing ownership; each write is preceded by a fresh check, which narrows this window but cannot close it.
- From fallback install, every checkout without this feature refuses applies and control-route configuration under this zone. Those checkouts' `--remove-route` can still delete the fallback; `sb remote coverage` then reports the zone as unsafe.
- A request whose host is outside every covered zone behaves as it does today, and may reach another site on the server.
- A covered name is not published in DNS, but it is not secret: Cloudflare, the server and anyone with the URL can see it. A private site still needs Basic Auth.
- Sites still differ from unknown names at HTTP. Coverage does not prevent enumeration.
**Limitations.** The nginx front door serves `sb host` routes and the HTTPS MCP control
route only. `sb deploy --expose`, instance aliases and `sb preview` refuse before any side
effect with `front_door_capability_unavailable`. Use a Caddy remote for those.

## Keeping hosted routes out of search results

Hosted targets are not indexed by default (spec 081). Under the default
`indexing: noindex`:

- Both front doors add `X-Robots-Tag: noindex, nofollow, noarchive` to every response of
  every hostname of the environment: served, redirected, gated, refused, auth challenges
  and `robots.txt`. Caddy applies it with `header { defer ... }`, so it replaces any
  value the application sends. nginx hides the application's value and adds its own
  with `always` on every server, location and if-block.
- Tailnet-only names (`sb host tailnet-name`, spec 078) carry the same header on both of
  their server blocks, always, and hide the application's own value.
- `robots` defaults to `deny`: the front door answers `/robots.txt` with
  `User-agent: * / Disallow: /` ahead of the proxy (the proxy moves inside its own
  `handle` so the two are mutually exclusive routes).

To let a site be indexed, say so explicitly:

```yaml
indexing: public   # no X-Robots-Tag; robots defaults to allow
robots: allow      # refused unless indexing is public
```

`tests/test_hosted_noindex.py` renders every route kind on both front doors and fails
if any can answer without the header.

### Refreshing an existing target's front door (spec 084)

A renderer change such as the noindex default reaches a target only when its route is
rendered again. A full `sb host apply` of the same revision is refused
(`unproven_staged_revision`) whenever the running application cannot be proven exact,
which is every target whose source revision is not declared. Refresh only the route:

```sh
sb host refresh-front-door --remote R --name <stack> --json            # plan, read-only
sb host refresh-front-door --remote R --name <stack> --confirm --json  # refresh
# or --target <project>/<environment>, or --project-dir DIR --environment ENV
```

MCP: `host_front_door_refresh(remote, target|name|project_dir, environment, confirm)`.

What it does:

- Renders the route (gate names included) with the current renderer from the current
  manifest, bound to what the target's last successful delivery recorded: loopback port,
  route name, front door (Caddy or nginx), DNS records (names, addresses, proxy setting),
  DNS coverage, certificate, and from now on a digest of the front-door declaration.
- Reloads it (not when it is identical to the installed route), then verifies it with the
  same checks an apply's edge step uses, privacy and route tag included.
- On any failure after the reload, puts the previous route back and proves it: the forced
  re-install the spec 081 private closure uses (validate and reload even when the file
  already matches; on nginx the route's own marker must answer), then a strict read-back.
  It reports `front_door_refresh_failed` with `restore`: `restored` or `restore_failed`.
  The previous route is the one the fail-closed rule allows back: for a private manifest
  it had to be a marked private route. An nginx route without a marker is refused up
  front (`front_door_refresh_route_unprovable`), since its restore could not be proven. Recording and auditing the outcome are part of that boundary: a
  refresh whose outcome cannot be saved is rolled back too, and a later audit or record
  error never replaces the reported restore outcome.
- Never touches Compose, containers, initializers, the checkout, DNS records, zone
  settings or certificates, and never records a delivery attempt. It needs no runtime
  proof and no durable job.

It refuses, before any change:

| Code | When |
|---|---|
| `front_door_refresh_fenced` | an apply, recovery, destroy or image activation owns the target, or recovery is uncertain |
| `host_apply_lease_held` | another controller holds the target lease |
| `front_door_refresh_no_route` / `front_door_refresh_route_unreadable` | no successful delivery on record, no installed route, or the route could not be read |
| `front_door_refresh_route_unprovable` | the installed nginx route has no marker, so a failed refresh could not prove it was put back |
| `front_door_refresh_declaration_changed` (`part`) | the manifest differs from the delivered record: `front_door`, `route_name`, `loopback_port`, `records`, `dns_coverage`, `certificate` or `declaration` |
| `front_door_refresh_certificate_missing` | the certificate is absent, pending, or does not cover every name (a refresh never issues one) |
| `front_door_refresh_names_changed` | the new route would serve other hostnames than the installed one |
| `front_door_refresh_upstream_changed` | the new route would proxy to other loopback ports than the installed one |
| `front_door_refresh_privacy_unproven` | `share.private`, but the installed route is not a Sandbox-marked private route |
| `front_door_refresh_would_publish` | the installed route is a marked private route and the manifest is not private |
| `front_door_refresh_auth_weakened` / `front_door_refresh_https_lost` | the new route would drop Basic Auth or HTTPS |
| `private_proxied_record` | a private target's name is proxied by Cloudflare |
| `front_door_refresh_secrets_missing` | the Basic Auth password secret is unavailable |

Each run appends `start` and `end` lines (digests, never route text, secrets or
addresses) to `$SANDBOX_HOME/runtime/front-door-refresh/audit.jsonl`; refusals inside the
lease add an `end`/`refused` line. Each line is written and synced under an exclusive
lock on the file, and a write that cannot complete fails the run (before the reload it
refuses, after it the previous route is restored); the next line starts on its own line, so
a partial one never hides it. The target record keeps `front_door_refresh` (last
outcome) and `front_door_declaration`.

A delivery fence does not stop a refresh. A `host apply` that is interrupted, or that fails
after it may have changed something, leaves its delivery record `unknown` (`effect_unknown`),
which makes the next apply refuse `required_evidence_missing`. An apply that failed before
it changed the site, also during the source upload, closes its record as `failed`, and the
next apply is admitted ([0029](decisions/0029-close-apply-refused-before-effects.md),
[0032](decisions/0032-close-apply-failed-before-reset.md)). The refresh holds the same effect lock and target lease as an
apply (so no apply or recovery is running), binds only fields a successful delivery
writes, and leaves that record as it is. Retire the attempt only before the next real
apply: `host retire-delivery` also marks an unproven runtime retired, so that apply
recreates the containers.
For a stack, select it by name: see [Retiring an attempt that left no
evidence](delivery-outcomes.md#retiring-an-attempt-that-left-no-evidence).

Limit: a target delivered before spec 084 has no recorded declaration digest yet. Its
first refresh is bound by the checks above (`legacy_binding: true` in the plan); a
front-door-only manifest edit since its last successful apply that those checks do not
see (indexing, robots, Basic Auth bypass lists, non-privacy share settings, health path)
is rendered once. Review the plan before `--confirm`.

Ephemeral routes deny too: `sb preview create` and the remote control proxy deny
`robots.txt` and send the same header by default (`_remote._caddy_proxy_command`), because a preview hostname is a
real public DNS record usually handed out with an autologin token in the URL. Fresh WP
instances also install with `blog_public=0`, which emits `noindex,nofollow` on every
page — the part that actually prevents indexing, since a `robots.txt` disallow alone
still permits URL-only listings from inbound links.

**Cloudflare can override all of this.** A zone with Cloudflare's managed
`robots.txt` / content-signals transform enabled has its own `User-agent: *` group with
`Allow: /` prepended to whatever the origin returns; on an equal-length path match the
least restrictive rule wins, so the managed `Allow: /` beats the origin's `Disallow: /`.
Verify what the edge actually serves (`curl https://<host>/robots.txt`), not just the
origin (`curl --resolve <host>:443:<origin-ip> …`). Turning the managed transform off is
a dashboard/API change in the Rulesets scope — a DNS/SSL-scoped API token cannot do it.

Set the referenced secret with `./sb host secrets --set MY_SITE_BASIC_AUTH_PASSWORD`.
On confirmed apply, Sandbox hashes the password on the remote and renders Caddy's
`basicauth` directive. Passwords and hashes are never committed, printed, passed in
argv, or included in the Compose environment. The gate is disabled when the block is
absent. Planning deliberately redacts the generated Caddy verifier; confirmed applies
fail rather than silently omit a declared gate.

`bypass_ips` is optional and accepts public IPv4 or IPv6 addresses. Any matching
client bypasses Basic Auth only when the request arrives through a Cloudflare proxy
and its `CF-Connecting-IP` header exactly matches a declared address. Direct requests
cannot spoof this bypass because Caddy also verifies the proxy source address against
Cloudflare's published ranges. On served routes, Caddy removes `CF-Connecting-IP`
from requests whose immediate peer is outside those ranges before forwarding to the
application. Applications may use that header for client identity only on a
Cloudflare-origin request; direct-origin requests reach them without it.

`bypass_paths` is optional and allows unauthenticated `GET` requests to exact,
non-root paths. It is intended for public discovery or health endpoints while the
rest of the hosted application remains behind Basic Auth.

`bypass_routes` is optional and permits only the declared HTTP methods on an
exact `path` or a segment-based `path_template`. A template must contain at
least one whole-segment `{parameter}`; Sandbox converts parameters to
single-segment Caddy matchers and does not accept raw regular expressions,
wildcards, root paths, or non-standard methods. Use this for machine protocols
whose application authentication must receive `POST` or Bearer-token requests
while the surrounding site remains behind Basic Auth. The application remains
responsible for authentication, authorization, rate limiting, and tenant
isolation on every bypassed route.

### Hosted WordPress login URLs

A WordPress hosting environment can opt in to a short-lived admin login link by
declaring its target MU-plugin path and login user in `sandbox.hosting.yml`:

```yaml
autologin:
  user: admin
  service: wordpress
  request_path: /wp-login.php
  container_path: /var/www/html/wp-content/mu-plugins/99-sandbox-host-autologin.php
  ttl_seconds: 900
```

After a successful deployment, issue a link explicitly:

```bash
./sb host login-url --project-dir /path/to/wordpress --environment production \
  --remote myvps --confirm
```

The returned `?sandbox_autologin=` URL expires after the requested lifetime (or the
manifest default) and can set an admin session once. Sandbox stores only a SHA-256
hash in the running container, never records the token in Git or host state, and a
new link replaces the previous unused link. Treat the returned URL like a password.
`service` selects the Compose service that owns the WordPress filesystem; it defaults
to `compose.service` for stacks where WordPress is also the public service.
`request_path` selects the public route that reaches WordPress; it defaults to `/`.

For a stack or recorded target, select it by name instead of a project directory:

```bash
./sb host login-url --remote myvps --name cfe-expiry-1111 --confirm
./sb host login-url --remote myvps --target demo-hub/sandbox --confirm
```

On a joined Tailnet remote the server ran `host stack up` and `host apply`, so the
stack record, its rendered manifest and the hosting state are the server's, not the
controller's. There `login-url --name|--target` works in two control calls. First it
reads the installed runtime's `job-capabilities`: the reply must carry the
registration's `target_identity` and `ownership_marker` and list
`host.login-url-here.v1` under `host_login_url_capabilities`. A runtime older than
control protocol 26 lacks it, so the controller refuses with
`login_url_server_unavailable` and `sb remote service migrate <remote> --confirm`
before anything is issued. A registration without a recorded identity or marker
refuses the same way; re-join or refresh it. Then the controller makes the token,
keeps it, and sends only its SHA-256 to `sb host login-url --here --token-sha256 <hash>`.
The installed owner checks that `--remote` is not one of its own remotes, resolves
the stack in its own records (anything else refuses with `sign_in_stack_unknown`),
and installs the hash in the stack's running WordPress container: one
`docker exec` refreshes the autologin mu-plugin when it is missing or different, and
a second, run as the docroot owner, registers the hash (decision 0011; no Git, compose-file or runtime-version check
takes part). It answers with one JSON line holding the link without its `#token`
fragment. The controller adds the fragment and prints the link
on its own stdout and nowhere else. The token never crosses the SSH channel, and the
link is never in argv, a durable job, a log, an audit line or a state file. Both
sides refuse inside a durable job (`job_output_refused`), because job output is
stored; that check reads `SANDBOX_DURABLE_JOB_ID` only.

A connection that never opened is tried up to three times. A timeout is also
retried: the retry sends the same hash, which installs the same entry, so it cannot
issue a second link. An exit 255 after the session opened is not retried. A
refusal names its code: `sign_in_wordpress_not_running` (start or reapply the
stack), `sign_in_wordpress_failed` (WordPress refused; the reason follows),
`sign_in_docker_unavailable` or `sign_in_manifest_unavailable`. No link is shown,
and an entry that was installed expires unused. This path issues the one-time
WordPress `autologin` link only: `--service`, `--email`, `--list`, `--revoke`,
`--uses` and `--permanent` refuse with `login_url_server_unsupported`, and a target
without WordPress autologin refuses with `sign_in_not_declared` (use
`sb host share create` for a share gate link).
`--project-dir` with `--name` or `--target` on a joined remote refuses with
`host_target_invalid`; `--project-dir` alone still takes the controller path.

A stack this controller applied (an SSH remote, not a joined one) signs in the same
way, with the two `docker exec` calls run on the remote over SSH as its login user. It
reads the stack record and the `autologin` block of its rendered manifest, and finds
the WordPress container by its Compose labels. It takes no target lock and reads no
host state, manifest validation or Compose files, so a neighbour's apply, an
interrupted apply or a re-lay does not block it. `--confirm`, the durable-job refusal
and the `sign_in_*` codes are the same; a missing or unprovisioned remote refuses with
`host_remote_unavailable`. A stack with a non-private `share:` block gets a WordPress
link here; before, it answered `login_entry_required`. A target that is not a recorded
stack or declares no WordPress autologin, and a request with `--project-dir`,
`--permanent` or a login-service option (`--service`, `--email`, `--save-email`,
`--list`, `--revoke`, `--uses`), keeps the controller manifest path, which also refuses
inside a durable job unless it only lists or revokes. The controller panel's "WordPress
admin" button uses this path too, with 120-second links.

On both the joined and the controller path, a stack whose `share.private` is true
refuses with `sign_in_private_route` before anything is installed: its primary
hostname answers only gate sessions, so the link could not open. Use
`sb host share create` for it.

For development access that must work repeatedly without expiring, add
`--permanent` explicitly:

```bash
./sb host login-url --project-dir /path/to/wordpress --environment development \
  --remote myvps --confirm --permanent
```

This mode is available only for native hosted WordPress `autologin` via the
controller manifest path. It cannot be combined with `--ttl-seconds`,
login-service selectors, email delivery, share-link management, durable jobs, or
joined-server `--here` / `--name` / `--target` delegation. Without this flag,
existing one-time links and their lifetime remain unchanged. Local development
auto-login is also unchanged.

The permanent link carries its key in a URL fragment. The browser removes the
fragment, then submits the key in a same-origin POST over HTTPS. GET and HEAD
requests cannot authenticate. JavaScript is required. WordPress must recognize
its public HTTPS connection (`is_ssl()` must be true). When TLS terminates at a
reverse proxy, configure WordPress to trust only that proxy; the helper
deliberately does not trust arbitrary forwarded headers or weaken this check.
The installed helper stores only the key's hash and configured user. JSON output
retains `url`, `expires_at`, `one_time` and `user`; permanent links report
`expires_at: 0` and `one_time: false`. Host state contains no bearer key.

Anyone holding the complete permanent link can sign in as that user until the
helper is replaced or removed. Keep it private; avoid accounts with more
privileges than needed. Issuing another native login link, permanent or
one-time, replaces the helper and revokes the previous link. Removing the
installed MU-plugin also revokes it. Removing the declaration from the manifest
alone does not revoke an installed helper. These actions do not log out sessions
already established, and a permanent link does not extend a WordPress session's
lifetime.

For a project that is not WordPress, `autologin` can instead declare a Sandbox login
service with named entries. See [login-service.md](login-service.md).

The default policy is Cloudflare-proxied DNS with Origin CA certificates and Full
(strict) TLS. Origin keys are generated on the VPS and never returned by Sandbox.

The edge check of an apply asks this computer for the address of each hostname. When the
answer is "no such name", which a resolver can remember for 30 minutes or more, the check
asks 1.1.1.1 and then 8.8.8.8 over HTTPS and connects to the address they give. TLS is
still verified for the hostname. Behind an HTTPS proxy (`https_proxy`) it does not do this.
A failed check names the hostname, the cause and which check it was, never the path itself:
`edge verification failed for app.example.com: HTTP 404 (healthcheck path)`. The other
labels are `root path` and `gate check path`.

Cloudflare can keep the DNS record of a hostname itself, for example for the custom domain
of a Worker. Such a record is read-only. `host plan` lists these names in
`cloudflare.provider_managed`, and `host apply` refuses with `dns_record_provider_managed`
before it changes anything. Remove the custom domain from the Worker first.

An environment can opt into a deployment-time, zone-wide Cloudflare purge:

```yaml
cloudflare:
  proxied: true
  tls: origin-ca
  cache_purge:
    on_deploy: true
    scope: zone_all
    zones: [example.com]
```

The zone list is explicit and must cover every declared route. `host plan` shows the
normalized routes and affected zones; `host apply` resolves all zones before sending
any purge request and records bounded per-zone acknowledgements in host status. Pass
`--purge-edge-cache` to an otherwise approved `host apply` to run the same purge on
demand. Acknowledgement means Cloudflare accepted `purge_everything`; it does not prove
global propagation, browser-cache removal, or that every location serves the new
frontend generation. Missing policy keeps existing deployments unchanged; an invalid
or unavailable enabled policy fails closed.

Nested hostnames that are not covered by the zone's edge certificate can opt into
DNS-only public ACME instead. Caddy then obtains and renews a publicly trusted
certificate, while Cloudflare manages only the DNS record:

```yaml
cloudflare:
  proxied: false
  tls: acme
```

This mode exposes the origin directly and does not provide Cloudflare CDN, WAF, or
proxy-header guarantees. Consequently, `basic_auth.bypass_ips` is rejected in this
mode; ordinary Basic Auth remains supported. Wildcard routes are also rejected because
they require a DNS-01 challenge and remote DNS credentials; declare each exact hostname.

Then use `wp_cli`, `fs_read`, `visit`, `run_tests`, etc. through the `sandbox-myvps` MCP
connection exactly as you would through `sandbox` locally.

On a shared VPS that will also host other apps (for example, Next.js), route every public
app by hostname through Caddy. Sandbox's control endpoint should get its own hostname
(`sandbox-control.example.com`), and your Next.js app should get another
(`app.example.com`). Plain sandbox WordPress instances still use high ports; avoid
`domains setup` unless you intend sandbox to add public hostname routes for those sites
too.

### Removing a hosted target

A hosted stack is not a Sandbox instance, so `sb instance delete` does not see it.
`sb host destroy` removes one target from its recorded state, with no manifest or
project checkout needed:

```bash
./sb host destroy --remote myvps --target my-site/sandbox            # dry run
./sb host destroy --remote myvps --target my-site/sandbox --confirm
```

After the last environment is removed, destroy checks the remote lifetime records,
the project runtime path, and running and stopped containers before deleting
`deploy-src/hosts/<project>`. Apply reserves rollback space before preparing the
source under the same project lock. A sibling apply lease, rollback reservation,
bind mount, or mount inside the source tree also keeps the source. JSON output reports the
outcome in `deploy_source_cleanup`.

It supports targets on the nginx and Caddy front doors. A Caddy route is removed
under the same host lock as every Caddy fragment apply
(`/run/lock/sandbox-hosting-caddy.lock`), then `caddy validate` and a reload run when
`systemctl is-active caddy` says active; only its exit code 3 counts as not running, and
any other answer, a timeout or a missing `systemctl` fails the destroy with state kept
(`edge_cleanup_failed`). The reload also runs when the file is already gone, so a retry
after an interrupted run still unloads the route. It removes the Compose stack's containers with their anonymous volumes
(`docker rm -f -v`), its volumes and networks, the images built for it (by its own
`<project>-<service>` tags, never forced, so a shared image survives), the edge route and its
certificates (including a Certbot lineage), the remote runtime
directory (where generated passwords live), the Cloudflare DNS records Sandbox
created (a record that existed before is restored to its captured value instead),
the Origin CA certificate, and finally the local state entry. A server CLI owner
apply publishes source only into a deploy-source
directory owned by the owner with no group or other write; anything else refuses
with `server_cli_owner_target_unavailable: owner source destination is unsafe`.
Sandbox creates it under `umask 022`; a directory made earlier by an SSH login with
umask 002 is `0775`. The message names that directory and the `chmod go-w` command to
run on the server. Containers, volumes and networks are selected by the Compose project label,
never through `docker compose down`, so a Compose file elsewhere on the host cannot
widen what is removed. Images are owned when they carry the project label and a
`<compose-name>-` tag; those must go, or the teardown fails with state kept. The
label alone does not prove who owns a tag under another name (a build-cache hit gives
two targets one image id), so an image built under an explicit `image:` name
(`xspeed-hub-sandbox/hub:pr-hub-710`) goes only when the target's own build recorded
it (decision 0009). Apply keeps a `built-images` file in the target's runtime
directory: before each `compose build` it claims the tags the build will write as
`<tag> pending`, after the build it records `<tag> <image id>`, and a
`compose.build: false` target claims the images it uses as `pending` — except a
`--local-images` apply, which records `<tag> <verified id>` for each verified
built/shared artifact image after confirming `docker image inspect` matches the
receipt ID under `.built-images.lock` (while pinned non-artifact images remain
`pending`). Destroy, `host stack down`
and the server reaper remove a recorded tag after the stack's containers, with a
non-forced `docker rmi` of the tag, only when the tag still names the recorded id, no
container (running or stopped) uses that id, and no other target's record names the
tag or the id. They hold the host-wide `runtime/hosts/.built-images.lock` while they
check and remove, and the claims take the same lock; a `compose.build: false` apply
whose claim cannot take the lock within 60s refuses, so retry it. Otherwise the tag is kept and
reported: `moved` (the tag now names another image), `claimed` (another target
recorded it), `shared` (a container uses it), `refused` (Docker refused), `unlisted`
(the lock, the container listing or another target's record could not be read), or
`unverified` (nothing recorded the tag). Removing a tag deletes the image only when
no other tag names it. Stacks applied before this change have no record, so their
tags stay; the server reaper and owner applies run this code only after
`sb remote service migrate`. JSON output lists them in `named_images` (`removed`,
`kept` with a reason). Untagged labelled images are kept. A target whose stack is
otherwise gone still reads `nothing to remove` and keeps such images
(`kept ... not proven ours`). Count fields in `--json`: `images` is owned tags;
`retained_images`, `retained_untagged` and `retained_refs` (at most 20 references
with safe characters) are the other labelled images, recorded ones included;
`recorded_images` counts the recorded tags that still name their recorded id,
`recorded_refs` lists up to 20 of them, and the dry run shows them as removable. After a confirmed
destroy, the target's lifetime record on the remote is released (forced, recorded as an
override) while destroy still holds the target lease, so a new apply's claim on the same
target can never be the record released; `host stack down` releases under the lease the
same way. The release names the copy destroy read, and the remote store compares it
under its lock: a record another copy claimed since is kept (`stack_copy_changed`).
This machine's stack records for the target on that remote are removed (only the copy
the remote record names, when it names one) with their `runtime/stacks/<slug>`
directory, which stays while a record of the same slug on another remote still uses it.
When the remote record cannot be read or released, no local record is removed
(`lifetime_unverified`). When the listing names the target's record as invalid, its
copy cannot be checked: nothing is released and no local record is removed
(`lifetime_invalid`), and the store refuses a release that names a copy for an invalid
record (`stack_record_invalid`) instead of setting it aside. `forgotten` in the JSON
output reports each case. Destroy refuses while the state file of the target, or of
any target sharing its Compose name, cannot be read.

Any failed step keeps the state entry, so the command can be re-run; Cloudflare
objects that are already gone count as removed. It refuses when another recorded
target maps to the same Compose project name (`site-blue/sandbox` and
`site/blue-sandbox`), and holds the target lock of every such name while it runs, so
a first apply of a colliding target waits. It also refuses when the target is fenced by an apply or recovery record
until you confirm nothing is running and pass `--clear-fenced`. Before its first remote
step destroy records its own fence on the target and on every name sharing its
Compose project, so a run that fails or is interrupted (the remote
shell may still be working) keeps apply, recovery and a second destroy out; re-run
with `--clear-fenced` once the earlier run has ended. When the teardown script itself
exited with an error (not a timeout or an SSH failure), the fence records that the run
ended, so a plain destroy or `stack down` retry proceeds; apply and recovery still
refuse (decision 0008). The error names the last lines the script wrote to stderr.
`host retire-delivery` refuses
while a destroy owns the target. Certificate cleanup also
reloads nginx, so a retry after an interrupted route removal cannot leave the old
route loaded. Before the teardown, destroy waits for the target lock and then takes the
shared host state lock briefly (another stack's apply only holds the global state lock during
its brief reserve and commit/drop phases, not across its effects). Both waits share one
`--lock-wait` budget (default 600 s), a busy lock is named on stderr while it waits, and
running out fails `host_lock_busy` with nothing removed. Destroy never holds the state lock
across an SSH call.

Destroy undoes the first adoption, but only for a record it can verify. For a record saved
with a snapshot, it reads the record by ID first: one Sandbox created is deleted, and one it
adopted is restored to what the first apply found. A change to its name, type, content, proxied
status, TTL or comment since the last apply leaves the record in place, reported with its ID and
zone; other provider fields are not compared. A record another hosted target holds in local state
is kept, and so is one whose snapshot is incomplete or names a different record.

Records saved before this check have no snapshot, so destroy still acts on them **without reading
them first**, and can overwrite or delete a later change; their saved previous value may even be
Sandbox's own record. The dry run marks these `check it by hand`: check them before confirming.

Destroy makes its Cloudflare calls and removes its state under the state lock (while
respecting any hostname reserved by another target's unfinished apply), with a fresh read of
local state. So on one
controller, a target that applies onto a record during the teardown keeps it, and destroy reports
`kept_shared`. The cost: a stalled Cloudflare request holds that lock for as long as it stalls (each socket
operation has a 30-second timeout, which is not a total deadline), and other targets' short operations
can refuse `operation_busy` meanwhile. A lock timeout or provider failure at this step keeps the fence and
the state (a local read or write that times out promises less: dry-run first), and is reported as `state_lock_timeout`, `provider_timeout`, `state_timeout` or the provider's
error; rerun with `--clear-fenced`. Earlier rows may already have been restored or deleted by then. A row with
a usable snapshot is read first, so a rerun acts on it only if it still matches: one already acted on normally reads
`already_absent` or `kept_changed`. A row another target now holds, or whose snapshot is unusable, is left alone
unread. A row saved before snapshots existed is acted on unread, so a rerun repeats
its restore or delete over any later change.

Limits: nothing detects a concurrent writer outside that lock. That covers another controller, which has
its own `hosts.json`; disposable remote previews; anything outside Sandbox; a failed apply whose DNS
rollback also failed, which leaves a provider record no state row names; and a record changing between
an apply's read and its write. Local state also cannot see uses of a record outside Sandbox. Spec 064 is the
planned fix for concurrent writers. A reused nginx Origin CA certificate keeps its recorded ID so destroy can
revoke it.

#### Forgetting a target whose server is gone

`host destroy` needs the server. When the server no longer exists, first `sb remote remove`
it, then drop each of its targets from local state:

```bash
./sb host forget --remote oldvps --target my-site/production            # dry run
./sb host forget --remote oldvps --target my-site/production --confirm
```

`host forget` contacts nothing: no SSH, no Cloudflare, no tailnet and no lifetime store.
It takes the locks in the order `host apply` does: the target locks `host destroy` takes, the
remote's registration lock, then the local state lock. Any of them still busy after 60
seconds gives `operation_busy` and changes nothing. Under the registration lock it refuses
(`remote_still_registered`) while the remote is still registered, so a live server's target
always goes through `host destroy`. It removes:

- the target's entry, plus any placeholder an interrupted destroy left on a target with the
  same Compose name. A real target with that name is kept;
- its `dns_cleanup_pending` rows and `coverage_release_pending` marker, also when no entry is
  left (state `markers_only`, then `markers_cleared`);
- this machine's `sb host stack` records for the target and their local files, as `stack down`
  would, after the state lock is released. Their tailnet mail names are not released, because
  that needs the tailnet. When a record cannot go, it is reported `kept`, the command exits 1
  (`"ok": false`, `"complete": false` with `--json`), and running it again finishes the job.

The output lists every DNS row the entry and its cleanup rows held (zone, record id, name,
type, content, and whether another target saved the same record), and each pending coverage
zone, because nothing records them afterwards: those Cloudflare records stay until removed
there. A row saved before snapshots existed shows its last saved value.

### Stack templates (`sb host stack`, spec 071)

One committed `sandbox.hosting.yml` can serve any number of short-lived stacks (one
per PR thread, say). Add a `stack:` block and placeholders; each stack then gets its
own project, hostnames, secret names and named loopback ports.

```yaml
version: 1
project: demo-hub-{slug}
stack:
  slug: '^[a-z0-9][a-z0-9-]{1,30}$'   # the stack name must fully match
  ports: [mailpit]                     # named ports, allocated per stack
  mail_hostname: mail-{slug}.example.test   # optional; mail-{slug}.<zone> is the default
environments:
  sandbox:
    host:
      primary: hub-{slug}.example.test
      aliases:
        - hostname: admin-{slug}.example.test
          mode: serve
    deploy:
      allowed_branches: ['{ref_branch}']
      require_clean: true
    secrets:
      values: {BRANCH_SLUG: '{slug}', MAILPIT_PORT: '{port:mailpit}'}
      generated: {PG_PASSWORD: 'DEMO_HUB_SBX_{SLUG}_PG_PASSWORD'}
```

A WordPress-only template can declare direct shared stacks on the same remote:

```yaml
stack:
  slug: '^[a-z0-9][a-z0-9-]{0,30}$'
  ports: [mailpit]
  uses: [dev]
```

`stack.uses` defaults to `[]`. It accepts at most four distinct literal stack names,
using lowercase letters, digits and hyphens (1–63 characters, first character
alphanumeric). The selected controller must already record each stack on the selected
remote. Plan and confirm validate references before effects; confirm repeats the check
under the controller registry lock. Invalid values, over-limit lists, duplicates,
self-reference and missing references have distinct `stack_uses_*` refusal codes.
Direct cycles are accepted; no transitive expansion occurs.

The relationship is stored on the controller. `stack list` includes `uses` in JSON
and text; older records default to empty. Delivery preserves relationships and reapply
replaces them. `stack down` reports `used_by` without refusing teardown. A relationship
creates no routes, inbox names, stacks or access grants. A stack's own inbox name
comes from `stack.mail_hostname`, or from `sb host tailnet-name add`. The panel opens each stack at `/hosting/<remote>/<slug>` and shows direct Shared
sections, recorded inbox links and delivered revision evidence. A controller without
recorded inbox names shows the supported setup command. One-link teammate access
and per-click sign-in are separate spec 088 work; this declaration alone does not
grant access.

A stack can show the service it connects to under **Connected to**:

```yaml
stack:
  slug: '^[a-z0-9][a-z0-9-]{0,30}$'
  facts:
    - label: API
      env_file: service.env
      key: SERVICE_URL
      kind: url
```

Set `SERVICE_URL=https://api.example.com` in `service.env`. The file must be a
regular file committed in the selected stack revision, relative to the stack's
`source_root`. Sandbox reads up to eight declared facts, with unique labels of
up to 32 characters and files of up to 64 KiB. Use literal, single-line
assignments. Values can be unquoted or quoted, and the last assignment wins.

Use `kind: url` for an HTTPS URL up to 512 characters with a DNS hostname and
without user information. `kind: text` is the default and accepts up to 128
characters, starting with a letter or digit. Text can include letters, digits,
spaces and `._:/+@-`. Missing values, invalid values and credential-like key
names such as `SERVICE_TOKEN` refuse the plan and apply. Declare only values
that anyone with panel access may see, including any URL path and query.

The stack record retains the declared labels, kinds and values. The panel
exposes the delivered values in `/api/hosting` under `page_access.facts`.
When a URL's hostname matches a server row for exactly one other stack on the
panel, the fact includes that stack's `page_path`. Reapply to update or remove
facts.

`stack up` reports the stack's site (`site_url`, and `site:` in text). When the
template's environment declares WordPress `autologin`, it also reports
`login_url_command`, the one command that prints the one-time admin link once the
apply job it submitted succeeds, for example
`sb host login-url --remote myvps --name demo --confirm`. It never prints the link
itself: no link exists until the apply finishes, and on a joined remote `stack up`
runs as a server job whose output is stored. A joined remote's controller prints the
same hint on stderr after the job receipt (with `sb host stack list` first when the
name is generated).

For spec 088 one-link access, declare complete per-route/inbox access on parent and
every direct used stack. See the [worked stack template](login-service.md#worked-stack-template)
for `route_sign_in`, reserved `$wordpress`, `inbox_sign_in`, capture and direct `uses`.
Source requires all four capabilities before key/grant effects; source support is
not proof of installed revision. V2 flat companion records, per-click pools, online
WordPress claims and schema-2 cleanup descriptors are documented in the
[access contract](../specs/088-stack-page-access/contracts/access.md), including the
source-defined attempt/list/revoke and coverage envelopes. Runtime acceptance is
unverified; source capability constants are not installed revision or capability proof.
Use the [future acceptance plan](../specs/088-stack-page-access/quickstart.md), which
confers no apply, migration or teardown authority. Apply resets gate tmpfs; explicitly
reissue v2 links. Apply resets legacy records too; the legacy reader does not preserve
them. Retained v1 pages remain readable with WP actions unavailable.

For recorded linked sites, optionally declare anonymous normal-route intent in the
stack's environment share block. For example, with `example.test` in the existing
`allowed_host_suffixes` and `wp-{slug}.example.test` recorded as a linked site:

```yaml
share:
  hostname: share-{slug}.example.test
  linked_access:
    wp-{slug}.example.test: open
```

`linked_access` defaults to `{}`. It accepts at most 16 exact canonical lowercase DNS
hostnames covered by `allowed_host_suffixes`, each mapped to literal `open`. URLs,
tokens, conditions and protected modes are refused. Every declared host must match
an actual recorded linked row; unused declarations are coverage gaps. A legacy row
with `access: open` alone remains unknown. To resolve `linked_access_unknown`, declare
that exact recorded hostname only after confirming its normal route is intended to
be anonymous. Known Basic Auth, private and other recorded restrictions still refuse.
Protected linked apps remain unsupported. Linking public WordPress adds its normal
route only and never adopts admin credentials or adds an admin sign-in.

This declaration records author intent plus known controls, the same boundary used
for an unmapped own route. It does not measure anonymous usability or detect
out-of-band application DB/auth changes. The frozen manifest and stack record are
revalidated before effects; no redeploy proof or access-generation writer is implied.
Linked rows show their own recorded valid commit/state, otherwise unknown, without
using the parent revision or claiming verification. Full runtime acceptance and
independent authentication review remain required before release.

Placeholders: `{slug}`, `{SLUG}` (upper case, `-` becomes `_`), `{port:<name>}` (the
name must be listed in `stack.ports`) and `{ref_branch}` (the branch `--ref` was
resolved from; empty for a detached commit). They are allowed only in `project`,
`host.primary`, each alias `hostname`, `deploy.allowed_branches`, `secrets.values`
values and `secrets.generated` source names. A placeholder anywhere else, or any
other brace pattern, is `stack_template_invalid`; the basic-auth route parameter
syntax (`/api/{id}`) is left to its own validation. `{port:...}` cannot appear in
`project`. Approved login-service paths additionally include share.hostname,
share.route_sign_in and share.linked_access hostname keys, entry hostnames and magic_link origins/pattern/
required_params values. Entry names, mapping values and inbox_sign_in stay literal;
regex replacements are escaped. A template is not deployable on its own: `host validate`, `plan`, `apply`
and the rest refuse it with `stack_template_requires_stack_up`. To inspect or exec
into a deployed stack, pass `--target` or `--name` (see `sb host exec` below).

```bash
./sb host stack up   --template ~/src/hub/sandbox.hosting.yml --name pr-12 --ref stack/pr-12 \
                     --remote myvps --plan            # changes nothing
./sb host stack up   --template ~/src/hub/sandbox.hosting.yml --name pr-12 --ref stack/pr-12 \
                     --remote myvps --confirm [--generate] [--port mailpit=8025]
./sb host stack list --remote myvps [--json]
./sb host stack down --name pr-12 --remote myvps --confirm
```

Tear a temporary stack down with `stack down --confirm` once its verification is
done, unless someone asked to keep the preview live. A stack you leave behind
expires after 3 days (the default TTL) and the server's cleanup reaps it then.

`up` resolves `--ref` on this controller (default: the checkout's `HEAD`; a branch
that exists only locally works, so does a commit or a remote-tracking branch) and
reads the template as committed at that commit, never the working file. With
`--confirm` it checks the commit out into a detached worktree under
`$SANDBOX_HOME/runtime/stacks/<slug>/source/`, writes the rendered manifest to
`$SANDBOX_HOME/runtime/stacks/<slug>/sandbox.hosting.yml` with `source_root` pointing
at that worktree, and submits the same durable `sb job-start --local ... -- sb host
apply ... --confirm` an ordinary manifest uses, so the clean-source, recovery
context, receipt and one-apply-per-target guards all apply. The rendered file is
accepted only at that path and only with a `source_root` inside that stack's own
worktrees; a copy elsewhere, or one pointing at another checkout, is refused. Stack applies publish the
source to the immutable `sandbox-source-<sha>` ref on the remote, so a force-pushed
PR branch never reads as diverged. The detached worktree passes the branch gate with
the recorded `ref_branch`; a detached commit passes only `allowed_branches: ['*']`,
and `['{ref_branch}']` refuses it with `stack_branch_unavailable`.

A template may sit in a subfolder of its checkout (for example
`stacks/wp-site/sandbox.hosting.yml`); its `source_root` is then that folder of the
worktree. The durable job binds exactly that source root (`job-start --project-dir
<source root> --exact-project-dir`), the root host apply admission checks, so it is
not widened to the worktree root and refused with `recovery_source_mismatch`. The
host apply's own `--project-dir` stays the rendered manifest's folder, as for any
manifest outside its source root.

Every `stack.ports` name gets a loopback port from 18100-18199 on that remote, chosen
by one read-only SSH probe (`ss` plus Docker's published ports) so it is not bound by
anything except the stack's own containers, and distinct from other stacks' ports and
recorded hosting loopback ports. The port is recorded with the stack and reused by
every later `up`; only `stack down` releases it. `--port NAME=N` pins a port (1024-65535)
and is refused when another stack owns it or something else is bound to it. On nginx
remotes, a managed Tailnet route also reserves its upstream port even when no process
is listening there. An interrupted route change holds any ports that nginx could
still be serving. If the journal cannot identify those ports, settle the route
before allocating new ports. Existing assignments stay in place. A new assignment,
including a pin, must use another port or wait for the route's owner to retire the alias. New web
loopback allocations skip 18100-18199; ports already recorded are untouched. Use the
port in Compose through the value, for example
`"127.0.0.1:${MAILPIT_PORT:-8025}:8025"`; the value reaches Compose through the
private `environment.env` file apply passes with `--env-file`.

**Inbox name (`stack.mail_hostname`).** On by default: a stack whose `stack.ports`
declares `mailpit` gets `mail-{slug}.<zone>`, where the zone is its rendered
`host.primary` without the first label (`hub-{slug}.example.test` gives
`mail-{slug}.example.test`). No default is made when no environment names a
primary or the default equals one of the stack's own hostnames, and
`mail_hostname: false` opts out. An explicit value wins: a hostname with exactly
one `{slug}`, allowed only when `stack.ports` declares `mailpit`; `stack up` refuses it when it
equals one of the stack's routes or a hostname another target holds. After every
completed apply of the stack, Sandbox publishes the rendered name as a
[tailnet-only name](#tailnet-only-hostnames-sb-host-tailnet-name-spec-078) at
`127.0.0.1:<mailpit port>`, through the same `add` flow (lease, edge lock, DNS
ownership, both probes). It is never a public route: the inbox holds every
account's sign-in links. A rerun is a no-op and a changed port replaces the
upstream.

Ownership is decided under the name store's lock. The record is tagged with the
stack (`stack` in the name's state). A name already published with another
upstream and no record for this stack (for example one added by hand) is refused
(`tailnet_name_upstream_differs`) and left alone; one with the same upstream is
adopted and tagged. A name tagged for another stack is refused
(`tailnet_name_stack_conflict`). `stack down` and `stack reap --remote` remove the
names tagged for the stack, each removal re-checking under the lock that the name
is still that stack's at the same upstream.

Every apply first sweeps tagged names whose stack is gone: one on its own Mailpit
port (live stacks never share a port), or one whose stack's lifetime record is
`reaped` with no live copy, or that has neither a lifetime record nor a stack
record on that machine. Without the lifetime listing nothing is swept. This is how
names left by the reap timer (which has no tailnet-name context) or by a removal
refused during `stack down` go away. Until that next apply, such a name keeps
serving its old port; a target that is given that loopback port in between is
reachable at the old name over the tailnet. Orphans and names not `published`
are never renewed.

Each apply renews at most one other live stack name within 30 days of expiry, the
earliest first, so an apply stays bounded. A host with too few applies needs
`sb host tailnet-name renew --all --remote R` (with `--server-held` for a joined
remote, below).

The name is published by the machine that runs the apply: the controller for a
registered remote, the server itself for a joined remote, a this-server stack or a
follow attempt. That machine needs the `tailnet_names` configuration, the
Cloudflare token reference (only the machine-level reference; a project's secret
profiles are not used here) and `lego` described below. Without the block the
apply still succeeds and reports `mail_name: {"status": "unconfigured"}`, with no
warning. Any other refusal (a host lock still held after four tries 20 seconds
apart, a DNS conflict) is reported in `mail_name` and on stderr, never as an apply
failure, and the next apply retries. On a server whose only interface address is
private, `add` cannot pick a public address for the exposure check and every
apply reports `tailnet_name_public_address_invalid`. The panel shows the stack's
Open inbox link once the name is published.

A joined remote's server holds these names in its own
`$SANDBOX_HOME/runtime/tailnet-names/`. Reach them with
`sb host tailnet-name list|add|renew|remove ... --remote R --server-held`, which runs
as a server job with the server's authority. `list` waits up to 480 seconds for
that job and prints the names, or exits 75 with the command that resumes the wait.
Without `--server-held` the command
acts on the controller's names as before. After a rollback to a release without
this feature, a rewrite of the record by that release drops its `stack` tag, and
`stack down` then leaves the name in place.

**Security.** On a joined remote this puts the Cloudflare token (DNS:Edit on every
zone in `tailnet_names.zones`) and the ACME account on the server that runs PR
stacks, readable by the Sandbox user there. Anything that runs as that user (a
build step, a container escape) can then edit any record in those zones or pass a
DNS-01 challenge for any name in them. Prefer a token scoped to a zone used only
for tailnet names. This needs human security review before it is enabled on a
server.

Runtime text publication sends bytes only on the selected owner's process stdin
or the registered remote's SSH stdin. A fixed eight-byte length header travels
on that same private stdin. Short or excess input refuses before publication,
so EOF from an interrupted transfer cannot publish a partial environment.
A private sibling stage is fully written
and fsynced before atomic replacement; the directory is fsynced afterward.
Equal content and mode leaves the destination unchanged. The publisher refuses
unsafe path components, symlinks, nonregular or multiply linked destinations,
foreign owners, broad writable modes, and changes observed before replacement.
Replies contain only `published`, `already_current`, `not_published`, or
`publication_unknown` status, without payloads or content digests. A completed
process with exit 1 and exactly `{"ok": false, "status": "not_published"}`
reports a known refusal before destination replacement. This does not assert
that earlier steps of the apply had no effects or clear an existing completion
fence. Missing, malformed, contradictory or unknown owner replies withhold
completion through the existing operation fence.
Receipt status values of the wrong JSON type also retain this fence and the
original apply lease; they do not become parser exceptions that permit cleanup.

The retained failure message includes only a bounded writer exit code and a
fixed receipt classification: a recognized status, `empty`, `invalid_json`, or
`invalid_shape`. It includes no raw stdout/stderr, recipient path, payload or
content digest. These observations describe that completed result and never
clear its unknown-outcome fence. Older generic failures cannot be reconstructed
from a later invocation or from current path metadata.

This publisher requires an installed owner revision containing
`sandbox/hosting/runtime_file_writer.py`; protocol 25 is unchanged. Source
readiness alone does not prove interrupted owner-path delivery. Before real
keys, verify the installed revision and exercise that path with synthetic data.
Caught interruptions clean up their own stage; SIGKILL or host loss can leave a
private stage and an unknown original operation. Retain its identity and fence
for recovery. Publication does not compare broker values with running containers
or authorize secret reconciliation, rotation, or application apply.

Missing generated secrets refuse `up --confirm` with `stack_secrets_missing` unless
you pass `--generate`, which creates them exactly like `sb host secrets --generate`.
Missing required secrets always refuse. `up` refuses while the stack's previous apply
job is still queued or running (`stack_apply_in_progress`) and a slug already used on
another remote (`stack_slug_in_use`). A failed submission keeps the stack record and
its ports; re-run `up`.

`down` runs the existing `sb host destroy` for the stack's target (nginx front door
only) and, only once that succeeds, removes the worktrees, the rendered manifest and
the record, releasing the ports. A destroy failure keeps all of them
(`stack_destroy_failed`). `list` shows slug, project, ref and commit, hostnames,
ports, and the last apply's status and time from the durable job.

The stack record's `commit` is the commit requested by the last apply that
completed, which the host records as its `recorded_revision`. `up` records the commit it asks for as
`last_apply.commit` and keeps `commit` at the previously delivered one (null before
the first delivery, shown as `not delivered`). `sb host apply` moves `commit` to
`last_apply.commit` when it completes, the same point that makes its durable job, and
so `last_apply.status`, succeed: the runtime was observed ready and, when the manifest
declares a `pushed_commit_sha` derived variable, reported that revision (a mismatch
fails the apply). Without such a variable the runtime revision is not observed, so
the delivery-outcome summary reads `incomplete` (`required_evidence_missing`) and names
`runtime_identity` among its [open checks](delivery-outcomes.md#open-checks); that
still moves `commit`, and only a `failed` or `unknown` summary keeps it back. It moves only for the apply the record is waiting for (same
`last_apply.request_id`). `list` and the next `up` also treat a succeeded
`last_apply` as delivered, so a missed write does not leave the record behind: an
apply job exits 0 only when it completes or when the same request id already holds a
succeeded delivery. A
failed, refused or cancelled apply leaves `commit` where it was, so `list` never runs
ahead of the server. A record written before `last_apply.commit` existed keeps its
`commit`, which may name a commit that was never delivered, until its next apply
completes. For this controller's own copies `list` reports that `commit`; the remote
lifetime record keeps the commit its claim was made for, which `list` shows for other
controllers' copies.

**Hostname ownership.** Every apply, a stack's or an ordinary one, refuses before any
effect a hostname that a different project already holds on the same remote, with
`hostname_owned_by_other_project` naming that project. Holdings are each target's
recorded hostnames (recorded from this release on), its DNS rows and shared-coverage
hostname, plus every recorded stack. A hostname held under shared zone coverage keeps
its existing `coverage_name_ineligible` refusal.

**Branch globs.** `deploy.allowed_branches` entries are case-sensitive shell globs in
every manifest: `feat/*` allows `feat/x`; exact names and `"*"` keep their meaning.

### Stack lifetime and per-copy identity (spec 077)

A stack is one copy, not one branch: several people, and one person several times,
can run stacks of the same PR on one remote. The remote holds the authoritative
record, one file per target at
`$SANDBOX_HOME/runtime/target-lifetimes/sandbox-host-<project>-<env>.json` (0600,
written under `.lock`, every change appended to `audit.jsonl`). The controller ships a
stdlib-only program (`sandbox/hosting/lifetime/hoststore.py`) over SSH to read and
write it, so records work on any remote with `python3`, before the runtime is
migrated. The controller's stack registry mirrors its own copies.

Every target has one lifetime:

| Lifetime | For | Reaped |
|---|---|---|
| `temporary` | default for every stack (a PR or feature ref, or a personal copy of the dev branch) | once its TTL passes (default 3 days) or its commit is merged into the repo's dev branch |
| `hosted` | the one canonical stack of a repo's dev branch on a remote, set with `--lifetime hosted` | never |
| `permanent` | apps that are not tied to a PR (Agent Notes, mockups) | never |

Record fields (flat, `schema_version` 1, agreed with the panel): `created_at`,
`updated_at`, `lifetime`, `lifetime_source` (`default|flag|classified`), `ttl_seconds`,
`expires_at`, `extended_count`, `owner`, `copy_id`, `slug`, `ref`, `ref_branch`,
`commit`, `repo`, `canonical`, `state` (`active|reaping|reaped`), and `reap`
(`{eligible, reason: expired|merged|null, merged_into, merged_at}`, recomputed when
listed). A classified target has null stack fields, `commit`/`repo` when known, and
`classified_by`/`classified_at`. `sb host stack list --remote R --json` returns the
same fields per row. Records are written to a temp file, flushed and renamed; a
malformed one reads as unclassified. The default TTL applies when a record is first
claimed: a stack claimed before the default changed from 14 to 3 days keeps its stored
`expires_at` until `stack ttl` renews it.

**No record is not a delete signal.** A target with no record, or an unreadable or
invalid one, is protected and listed as unclassified until someone classifies it.
Replacing or clearing an invalid record needs `--force-owner`; the bad file is
renamed to `<compose_project>.json.invalid-<epoch>` and kept, never overwritten.

```bash
./sb host stack up --template T --remote R --confirm                # generated name, temporary, 3d
./sb host stack up --template T --name dev --ref dev --lifetime hosted --remote R --confirm
./sb host stack up --template T --name pr-12 --ref stack/pr-12 --ttl 3d --remote R --confirm
./sb host stack ttl  --name pr-12 --remote R --ttl 14d --confirm      # expiry = now + 14d
./sb host stack list --remote R                                       # every owner's stacks
./sb host stack sweep --remote R [--checkout ~/src/hub] [--confirm]   # record merge evidence
./sb host stack reap  --remote R --plan | --confirm                   # server-side teardown now
./sb host stack limits --remote R [--per-owner 5 --total 40 --min-free-gb 20 --confirm]
./sb host classify --remote R --target agent-notes/production --lifetime permanent --confirm
./sb host classify --remote R --target mockups/sandbox --unclassify --confirm
```

**Identity and owner.** `up` claims the stack's name and Compose project on the remote
atomically before it creates a worktree or submits anything. The record names the
owner (an opaque controller id and a label: `--owner`, or the template checkout's
`git config user.name`; an email is refused with `stack_owner_invalid`, because the
panel shows labels to every tester) and a copy id. A name or project another owner or another
copy holds is refused with `stack_slug_taken` / `stack_project_taken`, naming the
holder, and nothing changes; it is never taken over. Re-running `up` from the
controller that made the copy updates it in place and keeps its lifetime and expiry;
from another machine, the same owner names the copy with `--copy <id>` (shown by
`list`). Ports and hostnames held by other records on the remote are refused too. With
no `--name`, `up` generates `<branch>-<owner>-<n>` (the lowest free `n`, shortened to
the template's slug rule), so every copy gets its own hostnames, ports, volumes,
database and Mailpit. `down` and `ttl` refuse a stack another owner holds
(`stack_not_owner`) unless `--force-owner` is given; the override is recorded.
On a joined remote the controller sends your `git config user.name` with `down`, and
refuses before it submits a job when the stack belongs to someone else. The server
compares the owner again before it removes anything. When neither knows who you are,
the refusal is `stack_owner_unknown` and names the recorded owner; pass `--owner`.

**Hosted.** `--lifetime hosted` needs the ref to be the template's `stack.dev_branch`
(default `dev`), and only one hosted stack per repo exists on a remote
(`stack_hosted_taken`). A hosted stack re-run at another ref is refused. After a
confirmed `up` of the hosted stack, `up` runs the merge sweep for that repo
on stacks with the same owner.

**Merges.** The server has no Git history, so a controller decides: `stack sweep`
fetches `origin/<dev_branch>` in a local checkout of the record's repo (recorded
stacks' checkouts, plus `--checkout`) and runs `git merge-base --is-ancestor`. With
`--confirm`, merged stacks get merge evidence on their record, which makes them
eligible. Squash- and rebase-merged branches are not reachable and wait for their TTL;
a closed, unmerged branch also waits for its TTL. Every `up` clears earlier evidence.

**Reaping.** The cleanup routine (`sb resources routine`) runs a hosted pass first on
every run, holding the reclaim guard and skipping a busy host; `sb resources cleanup
--tier safe|all --remote R --confirm` and `sb host stack reap --remote R --confirm` run
the same pass through the remote's installed `sb` (`stack_reap_unavailable` until the
remote runtime is migrated to a release with this feature). For each temporary record
that is expired or merged, and not claimed in the last two hours, the pass re-reads the
record under its lock, marks it `reaping`, lists the target's containers, volumes,
networks, own image tags, route file, certificates and runtime directory, writes one
intent line per item to `runtime/resources/deletions/hosted-<run>.jsonl`, then removes
the route (the nginx transaction; on a Caddy target the route file, then `caddy
validate` and a reload when Caddy is running, under the Caddy apply lock), the certificates, and the stack with
`host destroy`'s own command. Explicitly named image tags are kept because an image
label does not establish ownership of its tags. The source directory goes in the same command, with destroy's
guards (source lock, mounts, sibling apply leases, containers using it), only once no
other environment of the project remains; the outcome's `source` says what happened.
An explicit reap or a keep-set routine can then remove the host's own stack
record and `runtime/stacks/<slug>`. The directory walk refuses mounts, and
the reap can retry if deletion is incomplete. A follow keeps the stack record
and directory until it is removed. Only the
record of the reaped copy goes (same project, environment, slug and copy id); a record of
the same stack on another remote, or more than one match, is kept, and so is a match made
through a remote name this host itself registers (another machine, `other_remote`) or
whose remote registry cannot be read (`remote_unverified`). The slug directory stays
while another record uses it. The
record becomes `reaped`; an interrupted pass leaves `reaping` and the next run finishes
it. The outcome's `reason` ends with Docker's own last error line, redacted, and the
record keeps it as `reap_error` until a pass succeeds. A busy network is tried five
times, one second apart. It counts as removed only when Docker's network list no longer
has it. A container of another project that is still attached to the network is never
disconnected, so the pass fails and names the network. `sb host stack down` refuses a
`reaping` stack with `stack_reaping` and shows that error; the nightly cleanup retries it.
A target the pass skips (an unsupported front door, an apply in the last two hours, an
invalid record) is listed under `skipped` and counted in the routine's run record as
`hosted_<reason>`. Shared wildcard coverage and the fallback route are never touched.
A `reaped` record that left no DNS behind can be pruned by an explicit reap or
keep-set routine 7 days after its teardown finished
(audit op `pruned`, manifest kind `lifetime_record`), unless a stack record on the host
still names it.

**After a reap.** The server cannot remove per-hostname DNS records or the
controller's hosting state; the reaped record says `dns_left` when DNS may remain.
`sb host stack down --name <slug> --remote R --confirm` from a controller finishes
(destroy tolerates the absent remote parts) and removes the record.

**Limits.** A new copy is refused with `stack_limit_reached` when its owner already
holds `per_owner` active temporary stacks (default 5), when the remote holds `total`
records (default 40), or when free disk (the lower of `$SANDBOX_HOME` and
`/var/lib/docker`) is under `min_free_bytes` (default 20 GiB). Re-running a copy is not
a new copy.

Stacks created before this release have no record: they are unclassified and
protected until their controller re-runs `up`, which claims them.

### Following branches (`sb host follow`, spec 089)

A follow keeps one stack on a joined remote running the heads of declared GitHub
branches. It runs on the remote: a `systemd --user` timer polls every 5 minutes, so no
controller has to be online, and GitHub needs no webhook.

```sh
sb host follow add --remote team-dev --name dev \
  --repo setup=OWNER/dev-setup@main \
  --repo hub=OWNER/demo-hub@dev \
  --repo free=OWNER/demo-plugin@dev --repo pro=OWNER/demo-plugin-pro@dev \
  --prepare '{repo:setup}/stacks/follow-prepare.sh dev {repo:hub} {repo:free} {repo:pro}' \
  --stack-template '{dir}/worktrees/hub-dev/sandbox.full.hosting.yml' \
  --ref sandbox-env/dev --owner team-dev --generate
sb host follow status  --remote R [--name NAME] [--json]
sb host follow pause   --remote R --name NAME
sb host follow resume  --remote R --name NAME
sb host follow kick    --remote R --name NAME [--wait] [--max-wait S]
sb host follow run-now --remote R --name NAME
sb host follow key     --remote R --name NAME
sb host follow remove  --remote R --name NAME [--missing-ok]
```

`status` is one read on the remote: it starts no job, prints the follows themselves, and
is safe to poll. The reply must name the owner this controller registered, by machine
identity and ownership marker; any other reply ends in `follow_owner_mismatch` and shows
nothing. Only a remote whose release predates this read runs `status` as a job, like the
other commands. Every other failure is reported as it is and starts no job. On the host
itself, `sb host follow status --here` is the same read.

For a failed follow, [`host follow status` includes the retained failure and the next read](host-follow-diagnosis.md).

<a id="kick"></a>**After a push: `kick`.** `sb host follow kick --remote R --name NAME --wait` looks for
new commits now, not at the next poll, builds them and waits. It prints one result, so
there is no need to read `status` again and again. On the host itself use `--here` in
place of `--remote R`.

| `result` | exit | meaning |
|---|---|---|
| `applied` | 0 | the newest commits run |
| `unchanged` | 0 | nothing new to build; `reason` is `up_to_date` or `unused_change` |
| `started` | 0 | only without `--wait`: a build runs |
| `failed` | 1 | `reason`, the last log lines (`log_tail`) and often `next_cmd` |
| `still_running` | 75 | the wait is over (480 s, or `--max-wait`) and the build goes on, or something else holds the stack (`reason`): run `wait_cmd` |
| `unknown` | 75 | the kick or the build ran, but its answer could not be read: run `wait_cmd` |

With `--json` the result includes `ok`, `stack`, `result`, `heads`, `seconds`, `reason`, `error`,
`log_tail`, `log_cmd`, `wait_cmd` and `next_cmd` when they apply. Failed attempts can also
include `phase`, `failure_code` and `next_step`. `wait_cmd` is the same
kick, and it is always safe to run again. If a build is already running, the kick joins
it and then looks once more, because that build may be of older commits. A stack never
gets two builds at a time. Commits that failed before are not built again: the kick
shows why they failed, and `run-now` tries them again. A paused follow is refused
(`follow_paused`). So is a stack whose lease is older than 3 hours (`target_lease_held`,
exit 1): waiting does not free it, see [host_apply_lease_held](#host_apply_lease_held).
A server with an older release answers `follow_kick_unsupported`.

The kick itself is a short job on the server. It runs the timer's own poll for this one
follow, in a unit of its own, and the wait stays on your side. A timer poll that meets a
kick waits up to 60 s for it instead of losing its turn. A kick that meets another poll
gives up after 3 s and is tried again from your side, so `pause` and `run-now` get through.

Every other command runs on the remote as a server CLI durable job (like `host stack up`). It
reads no local checkout, so it stages a fixed one-file source
(`$SANDBOX_HOME/runtime/server-cli/control-source`) instead of the current directory and
works from any directory. Each one, `status` included, appends a line to the remote's follow audit
(`$SANDBOX_HOME/runtime/hosting/follow/audit.jsonl`); a command refused after its job
context is known appends a `refused` line with its code. Every refusal or error prints
one `{"ok": false, "code": ..., "error": ...}` line (`--json`, `tick`, `apply`) or one
`code: message` line, never a traceback; an unexpected one is `follow_internal_error`,
and a changed retained job context keeps its own code
(`server_cli_owner_target_unavailable`). Only joined (admitted Tailnet)
remotes are supported; anything else is refused with `follow_requires_joined_remote`
before a write. The remote's runtime must be migrated to a release with this feature.

**The declaration.** `--name` is the stack slug. Each `--repo NAME=OWNER/REPO@BRANCH`
(1-8, GitHub only) is cloned into the follow's own directory on the remote; the first
one is the source of the attempt job. `--prepare` is one command line, split like a
shell would but run without one, with `{dir}` (the follow's directory), `{name}`,
`{repo:NAME}` (a clone) and `{commit:NAME}` (its head) filled in; it also gets
`SANDBOX_FOLLOW_DIR`, `SANDBOX_FOLLOW_REPO_<NAME>` and `SANDBOX_FOLLOW_COMMIT_<NAME>`, and
`--prepare-timeout` (60-7200 s, default 1200) bounds it. `--stack-template` must start
with `{dir}` or `{repo:NAME}` and resolve inside the follow's directory after the
prepare step ran. `--ref`, `--owner` (required), `--environment`, `--lifetime`, `--ttl` and
`--generate` are passed to `host stack up` unchanged, so with `--ttl 30d` every apply
gives the stack 30 more days. Running `add` again for a name
replaces the declaration and keeps its state. One follow per stack name.

**Branch and lifetime.** Each clone is checked out on a local branch named after its
tracked branch, at the fetched head, so the default `--ref HEAD` names that branch.
When the template is under `{repo:NAME}`, the stack's lifetime follows that repository's
tracked branch: `--ref` must be its fetched head or a commit that descends from it (for
example an overlay branch the prepare step committed on top), or the attempt fails with
`stack_source_unrelated`. `--lifetime hosted` then works when that tracked branch is the
template's `dev_branch`. The stack record keeps `ref` and its branch and adds
`source_branch` and `source_commit`; the remote lifetime record names the tracked
branch as the stack's branch. A `{dir}` template keeps the plain `host stack up` rule:
hosted only when `--ref` itself names the dev branch.

**Deploy keys.** `add` (and `key`) creates one ed25519 key per repository with
`ssh-keygen` in `follow/keys/` (0700, private file 0600, named `github-<hash>` after a
hash of the repository URL, so no two repositories share a file) and prints only the public key
and its fingerprint, with the GitHub page to add it at: Settings > Deploy keys, leave
"Allow write access" unchecked. The private file never leaves the remote, and Sandbox
never reads it; `ssh` uses it with `IdentitiesOnly`, no agent, batch mode and GitHub's
published host key pinned in the follow's own `known_hosts` (`StrictHostKeyChecking=yes`;
a rotated GitHub key fails closed until Sandbox is updated). Keys are shared by follows
of the same repository and are kept by `remove`. The prepare step runs as the same
Linux user and could read them: it is owner-declared code, so review it.

**Each poll** holds a host-wide lock (an overlapping timer poll waits up to 60 s, a kick 3 s, then it exits) and, per follow, in
this order: an attempt still running is left alone; a finished attempt job that did not
record its outcome is recorded as failed from its lifecycle; an attempt whose job the
job registry cannot answer for is kept (`attempt_state_unknown`) and asked about again,
for up to 12 timer polls (about an hour), before it is recorded as failed; then it fetches
the tracked branches, up to five repositories at a time (`fetch_failed` is recorded and retried on the next poll), and
decides. An unexpected error in one follow is recorded as that follow's last check
(`follow_poll_error`) and the poll goes on with the next follow.

| Reason | What happens |
|---|---|
| `paused` | nothing |
| `stack_removed` | the follow had applied the stack and its stack record is gone (`stack down`): the follow pauses itself; it never recreates it |
| `stack_reaped` | server cleanup reaped the stack (its lifetime record on the remote says `reaped`): the follow pauses itself |
| `up_to_date` | heads equal the last applied heads |
| `unused_change` | a repository moved, but none of [the paths its followers use](#paths-a-follow-uses) changed since the last applied heads |
| `waiting_after_failure` | heads equal the heads of the last failed attempt |
| `target_lease_held`, `stack_apply_active`, `stack_apply_outcome_unknown`, `stack_reaping` | busy: skipped, checked again next poll; the follow never breaks a lease. A lease whose holder is a recorded apply or destroy job with a proven end is not busy: the attempt's apply [takes it over](#taking-over-an-ended-jobs-lease) under the same proof. An apply that was stopped (deadline, cancel, supervisor failure) stays busy until the host restarts or a person applies: a container it ran may still be working, so check `docker ps` first. The follow's own apply keeps this rule when it takes the lease |
| `stack_expired` | the temporary stack is past its time, and `host stack up` would refuse it: nothing is built. `sb host stack ttl --name NAME --ttl 7d --confirm` renews it, and the next poll goes on. A follow added with `--ttl` renews its owner's stack itself with its next new commit |
| `heads_changed`, `retry_requested` | an attempt starts |

<a id="paths-a-follow-uses"></a>**Paths a follow uses.** By default every new commit of a
followed branch starts an attempt. A repository can say what its followers really use, in
a committed `.sandbox-follow-paths` at its root: one plain path (file or folder) per
line, and `!pattern` for files below them that never matter.

```
# only the stack files; not their notes
stacks/
!*.md
```

A commit that changes none of them starts nothing (`unused_change`), and `applied` keeps
the commit the stack was built from. The next attempt, whatever starts it, uses the newest
head. Any doubt rebuilds: no such file, a change to the file itself, a named path that the
new commit does not have, or a commit the clone no longer holds. `run-now` always builds.
After a failed attempt a new head is compared with the failed one, because that attempt
may have changed part of the stack. Going back to the applied commit then builds it again.

Nothing counts as applied after `add`, so the first poll applies once. Starting an
attempt checks every clone out at its fetched head, records the attempt (heads, request
id and the exact `job-start` argv), and submits one top-level server CLI job,
`host follow apply --attempt ID`, with the origin remote name and routing the `add` job
carried. An unknown acceptance is replayed with the identical argv and request id only.

**The attempt job** holds the follow's apply lock, checks that it is the recorded
attempt and the clones are still at its heads, runs the prepare step, then runs `host
stack up` in its own job context, the same code a dispatched `host stack up` runs:
`--plan` first (an apex hostname, meaning a registrable domain such as `example.com`
or `example.co.uk`, refuses the attempt with `follow_apex_hostname_refused`), then
`--confirm`, whose apply is the nested job a person's would be. Before the prepare step,
after it and again right before `--confirm`, the attempt re-reads its target. If the
target became busy, the attempt ends as `busy`: that is not a failure, and the next poll
tries the same heads again (a `run-now` retry stays requested). The same happens when
`host stack up` refuses because another apply is running or its outcome is unknown, and
when the nested apply fails while another holder has the target (a lease taken in
between; a lease the failed apply itself left counts as `failed`), and when
it exits 75 because another apply held the server's compose-publish lock or the remote's
registration lock for the whole wait (`server_lock_busy`; nothing ran). An apply waits up
to 300 s for the registration lock, so follows started by one push queue instead of
failing `remote_registration_busy`. If the
stack was removed or reaped meanwhile, the attempt ends as `removed` and pauses the
follow. Cancelling or stopping the attempt job stops the prepare step's process group
first (SIGTERM, then SIGKILL 10 s later; `follow_prepare_cancelled`), also when the
stop lands while a timed-out prepare is being stopped or just as it exits. Otherwise it waits for the apply job and records
`succeeded` (the heads become the applied heads) or `failed` with a reason. The follower never
removes or rolls back anything: after a failed apply the stack is exactly as a failed
`host stack up` leaves it. Failed heads are not tried again until a branch moves or the
owner runs `run-now`.

**An interrupted earlier delivery.** A delivery whose owner stopped before recording an
outcome (the attempt job or its apply was killed mid-apply) fences every later apply of
the target with `required_evidence_missing`. Before the prepare step the attempt reads
the target's recorded delivery. When it is still open and its job has ended, and its
request id is one this follow's own attempts submitted (the nested apply id derived from
an attempt job id in the follow's audit), the attempt retires it as
`sb host retire-delivery` would, audits `predecessor_retired` and goes on. A delivery the
follow did not start is never retired: the attempt fails with
`follow_predecessor_not_owned`, and `status` puts the exact
`sb host retire-delivery --name ... --original-request-id ... --confirm` command in
`last_check.reason` and `last_check.next_command`; run it, then `run-now`. A retirement
that fails names the same command (`follow_predecessor_retire_failed`); one that closed
the delivery but could not take the host state lock within 600 s fails
`follow_predecessor_cleanup_pending` and names `sb host status` for the stack. A predecessor
whose job still runs makes the attempt `busy`. A canonical stack's apply also
checks its owner's temporary stacks for merges (spec 077).

**Owner controls.** `pause` stops new attempts (one already running finishes and is
recorded) and `resume` re-enables them without retrying failed heads. `run-now` sets a
one-shot retry, which also re-applies unchanged heads, and starts a poll at once; it is
refused for a paused follow (`follow_paused`). `remove` is refused while an attempt runs
(`follow_attempt_running`), deletes the declaration and, with the last follow, the
timer, removes the follow's clones (`work/<name>`; the stack renders its own worktrees)
and the deploy keys of its repositories that no remaining follow uses, and keeps the
stack. The key added in GitHub stays there. With `--missing-ok`, `remove` of a follow
that is already gone succeeds and still removes any clones left under `work/<name>`:
`{"ok": true, "action": "follow-remove", "name": ..., "follow": "absent", "work_dir":
"removed" | "absent" | "kept:<why>"}`. Without it, a missing follow is `follow_not_found`.
A follow that pauses itself as `stack_removed` or `stack_reaped` also removes its clones;
`resume` fetches them again.
`status` shows the tracked branches, key fingerprints, applied and failed heads,
the last attempt with its job ids, and the last poll's reason.

**Files.** Under `$SANDBOX_HOME/runtime/hosting/follow/`: `follows/<name>.json`,
`audit.jsonl`, `keys/`, `known_hosts`, `work/<name>/repos/<repo>`, `locks/`. Timer:
`~/.config/systemd/user/sandbox-stack-follow.{service,timer}` (needs user lingering;
`follow_timer_unavailable` otherwise). The service runs `$SANDBOX_HOME/sb-src/sb`, the
link to the `current` release, so after `sb remote service migrate` the next poll runs the
new runtime. A timer written by an older release names that release's own `sb`; the first
`run-now` after the migrate rewrites it.

**Where an attempt runs.** The poll is a `Type=oneshot` unit, and when it exits systemd
stops everything in its cgroup. So the poll never starts the attempt job in its own
cgroup: it runs `job-start` under `systemd-run --user --scope` as a transient
`sandbox-follow-<attempt>-<suffix>.scope`, which ends when the attempt's supervisor and
the apply job it starts have exited. That also keeps attempts out of the remote
service's cgroup, so a service restart does not stop them. A host without
`systemd-run`, or where it cannot start a user scope (checked with a no-op scope first),
refuses the submission (`submission_refused`) instead of starting the attempt inside the
poll. `run-now` starts the same poll unit and takes the same path. Stopping the poll or
removing the follow does not stop a running attempt; cancel its job with
`sb job-cancel <job_id>` (`follow status` shows the ids).

**File modes.** The poll runs with `UMask=0077`, which keeps the follow's state, keys and
work directories private (`work/` and `work/<name>/repos` stay 0700; leave them so). The
attempt job runs with a fixed umask of 0022, the user manager's default under which a
controller's apply runs in the remote service. So the stack's source worktree and the
prepare outputs get a controller apply's modes. After each checkout the poll also resets
the follow's clones: tracked files to 0644 (0755 when executable in Git), every directory
to 0755, and untracked files an earlier attempt left (build outputs, `vendor/`) gain group
and other read, plus execute where the owner has it. That repairs clones made before this
fix. `.git` and symlinks are never changed or followed. The prepare step runs at 0022 too,
so anything it writes outside the follow's work directory, such as caches in `$HOME` or
`/tmp`, is readable by other local users unless it sets its own modes; write credentials
with explicit modes. Without this, an image built by a follow kept 0600 and 0700 modes,
and a container running as a non-root user could not read them.

### Running a command in a hosted service (`sb host exec`, spec 074)

```bash
<producer> | ./sb host exec --remote myvps --target hub-pr-12/sandbox --service hub \
    -- sh scripts/sandbox-hub-env.sh node scripts/dev-attach.mjs --site-url https://wp-pr-12.example.test
./sb host exec --remote myvps --target example-site/production --service wordpress \
    -- wp option get siteurl
./sb host exec -n --remote myvps --name pr-12 --service hub --json --timeout 60 -- sh -c 'id -u'
```

`host exec` runs one argv inside a running service of a target this controller
recorded with `host apply` or `host stack up`. On the remote it is `timeout
--kill-after=10 N docker compose ... --profile '*' exec -T <service> <argv>`, with the
same `-p sandbox-host-<project>-<environment>`, `--env-file` and `-f` files apply
uses. The command runs as the service's own configured user: there is no user,
working-directory or environment option, and none is added.

- **Target.** `--target <project>/<environment>`, or `--name <slug>` for a stack.
  A stack recorded for that remote resolves to its rendered manifest under
  `$SANDBOX_HOME/runtime/stacks/<slug>/`; any other target is read from the manifest
  in `--project-dir` (default: the current directory), which must declare that
  project. The target must also be recorded in this controller's hosting state for
  that remote, else `host_target_unknown`. `--service` must be one of the deployed
  Compose services (`config --services`), else `host_exec_unknown_service`.
  A folder without the target's `sandbox.hosting.yml` is refused with a request for
  `--project-dir`. If a stack's rendered source lost its Git repository because the
  repository moved, the refusal names the old path and the `git worktree repair` command.
- **stdin.** The caller's stdin descriptor is handed to the `ssh` child, so the
  bytes go straight to the command's stdin and end at end of input. Sandbox never
  reads them, so they never reach the remote command line, the child's environment,
  logs, job records, the audit file, feedback or `--json` output, except whatever
  the command itself prints. A terminal stdin is replaced by `/dev/null`; no TTY is
  allocated. The SSH session does not share a ControlMaster.
- **Output and exit status.** stdout and stderr stream back; `sb` exits with the
  command's status, passed through unchanged. Refusals exit 1 and usage errors 2.
  An SSH failure, or an `ssh` that cannot start, is 255
  (`host_exec_transport_failed`; a command that itself exits 255 reads the same). `--json` prints one object with `ok`, `code`, `exit_code`, `remote`,
  `target`, `service`, `duration_ms` and the captured `stdout`/`stderr` (1 MiB each,
  with `stdout_truncated`/`stderr_truncated`); `ok` is true only for exit 0. On a
  joined remote the output is captured too, with the same 1 MiB cap per stream: without
  `--json` a cut stream prints `host_exec_output_truncated` on stderr, and a command
  that exited 0 exits 3. Read larger output in parts (`dd bs=700000 skip=N count=1`).
- **Busy targets are refused, never waited for.** `host_target_busy` when the
  stack's apply job is accepted, queued, running or cancelling, when the hosting
  record holds an active apply, recovery, destroy or image activation, or when the
  target's apply lock is held at that moment. The check is made once at start; an
  apply started later may restart the service under a running command.
- **Timeout.** `--timeout` is 1-3600 seconds, default 300. At the limit the server's
  `timeout` stops the Compose exec client (TERM, then KILL 10 seconds later) and
  `sb` exits with that status, 124 or 137, labelled `host_exec_timeout`. A command
  that itself exits 124 or 137 after the deadline gets the same label, so the label
  is inferred; the status is never rewritten. Docker does not signal a process
  started by `exec` when its client goes away, so a command that ignores end of
  input can keep running in the container. If `ssh` is still running 40 seconds
  after the deadline, a local watchdog kills it and the run is
  `host_exec_watchdog_expired` (exit 255): the status never arrived. The server's
  `timeout` still stops the exec client on its own; check the service with
  `sb host status --remote R --target P/E`.
- **Audit.** Each run that reached the remote appends one line to
  `$SANDBOX_HOME/runtime/host-exec/audit.jsonl` (0600): `at`, `remote`, `target`,
  `service`, redacted `argv`, `exit_code`, `code`, `duration_ms`. Nothing else. A
  server-owner exec that takes over an ended exec job's target lease also appends a
  `lease_takeover` line with `previous_job_id` and `job_id`; if that write fails, exec
  prints a warning and still runs
  ([`host_apply_lease_held`](#host_apply_lease_held)).

Joined-owner exec retains binary output in private, original-job-bound artifacts.
The effect deadline remains the original request's deadline.

On a joined remote the request is bounded, and the controller checks the bounds
before it submits anything:

| Input | Limit | Refusal (nothing ran) |
|---|---|---|
| stdin | 1 MiB, first byte within 5 seconds, end of input within 30 seconds | `host_exec_stdin_too_large` (exit 2), `host_exec_stdin_timeout` |
| argv after `--` | 256 arguments and 64 KiB | `host_exec_argv_too_large` (exit 2) |
| quoted command line | 124 KiB (Linux takes one argument of at most 128 KiB) | `host_exec_argv_too_large` (exit 2) |

A command that needs no input still waits for stdin to end. If the caller holds a
pipe open, as some agent shells do, pass `-n` (`--no-stdin`, like `ssh -n`) before
`--`: stdin is never read and the command gets empty input. Without `-n`, a stdin
that is open but sends nothing for 5 seconds is refused; `--stdin-wait SECONDS` (1-30)
gives a slow producer longer. `sb wp --remote R --stack S` takes both options. The command never runs with
empty input by guesswork, so a slow producer cannot become an empty run.

Send large input on stdin, not as argv chunks:
`sb host exec --remote R --name S --service web -- sh -c 'cat > /tmp/in' < FILE`.
stdin is read once into an anonymous file and only its size and SHA-256 travel
in the request. A refusal before acceptance names its cause in `code`, with
`acceptance: not_accepted`. Examples: `host_exec_unknown_service`,
`server_cli_exec_capability_unavailable` (the server runtime lacks the exec
contract), `server_cli_exec_deadline_expired` and `host_exec_stdin_mismatch`. When the
target's server records change between the controller's read and the server's
(an apply, a TTL change, share activity), the server answers
`server_cli_exec_target_changed`. It accepted nothing, so the controller reads the
target again and resends the same request ID and stdin, up to three sends within
`--timeout`. A server runtime older than named refusals reports only
`server_cli_exec_refused`. When all of the server's job slots are busy, the
accepted job waits for one inside `--timeout`, minus 26 seconds kept for a minimum
run, the kill grace and the lease release. It is not refused at once. The wait is
part of `--timeout`. If no slot frees in time, the result is
`anonymous_stdin_capacity_unavailable` and nothing ran. Waiting, named server
refusals and the resend need the server runtime from this revision
(`sb remote service migrate`). Until then the controller still checks the bounds
first, and an older server refuses a busy slot at once. Each result read has
a separate finite 60-second budget for authenticated status, output metadata and
artifact retrieval. A terminal read may finish after the effect deadline; it
does not submit or repeat the command. Missing or cancelled capture still refuses.

Every other failure on a joined remote says how far it got. In `--json` output,
`acceptance` is one of:

| `acceptance` | Meaning | What to do |
|---|---|---|
| `not_accepted` | nothing ran | follow `hint`, then run the command again |
| `unknown` | the request was sent and no receipt came back; it may have run | look for `request_id` with the `sb job-list` command in `hint` before running it again |
| `accepted` | the server has the job, but this machine could not read its result or write its output | read the job with the `sb job-status` and `sb job-artifact-get` commands in `hint` |

When the cause is known, `step` (`identity`, `target`, `capability`, `stdin`, `submit`,
`job`, `output` or `capture`) and `cause` name it, for example `step: identity`,
`cause: remote_unreachable`. `error_type` is added for an unexpected error. No server
path or raw error text is printed. A read-only step that fails for a passing reason,
such as a dropped connection, is tried once more. Nothing is repeated after the
request was sent.

- `host_exec_timeout`: the command reached `--timeout`. It ran in part and its output
  was not kept. `host_exec_job_timed_out`, `host_exec_job_cancelled` and
  `host_exec_job_interrupted` mean the server job itself was stopped; the text says
  whether the command had started. `host_exec_result_missing` means the job failed
  without printing a result. `sb` exits 1 for these four.
- `host_exec_output_write_failed`: the command finished, but the program reading `sb`'s
  output had stopped, as with `| head`. The message goes to stderr and has the
  command's exit code. `sb` exits with that code, or 1 if it was 0.
- `host_exec_unknown_service` lists the running services in `services`.

A pipe between two `sb host exec` commands needs `--stdin-wait 30` on the reader,
because the writer's first byte takes longer than 5 seconds.

**`--target` on read-only commands.** `host logs`, `host status` and `host diagnose`
take the same `--target` or `--name` with `--remote` and resolve them the same way,
so a stack can be inspected from the checkout that holds its template instead of
failing with `stack_template_requires_stack_up`:

```bash
./sb host logs --remote myvps --target hub-pr-12/sandbox --lines 200
./sb host status --remote myvps --name pr-12 --json
```

For status and diagnosis, a named stack uses the server record. An implicit
checkout is uploaded for `--target P/E` only when its nearest hosting manifest
declares project P and environment E. Use `--project-dir` to select a checkout
explicitly.

### Tailnet-only hostnames (`sb host tailnet-name`, spec 078)

Puts an app that listens on a remote under a normal HTTPS name, such as
`mail.example.test`, reachable only over the tailnet. The remote must use the
nginx front door (`sb remote add --front-door nginx`) and have its tailnet
IPv4 recorded (`tailscale_host`, written by `sb remote join` or `provision`).

```bash
./sb host tailnet-name add mail.example.test --remote myvps --upstream 127.0.0.1:8025
./sb host tailnet-name list --remote myvps
./sb host tailnet-name renew --all --remote myvps          # only names within 30 days of expiry
./sb host tailnet-name remove mail.example.test --remote myvps
```

`add` runs these steps. Each one checks first and skips itself when already
done, so a rerun after any interruption finishes the rest, and a rerun on a
published name changes nothing.

1. **Preflight**: nginx is installed, active and passes `nginx -t`, includes
   `conf.d/*.conf`, and serves the name nowhere else; the remote holds its
   tailnet address. Anything already at the name's reserved paths that
   Sandbox did not write is refused and left alone
   (`tailnet_name_unmanaged`): a block counts as Sandbox's only when it is a
   root 0600 regular file whose first line is this feature's header for the
   same name, and a certificate directory only when it holds a valid
   `managed.json` marker. A symlinked or group/world-writable path is
   `tailnet_name_remote_path_unsafe`. A new directory is built under a
   staging name with its marker and renamed into place, and a removed one is
   renamed to a tombstone before it is emptied, so a crash never leaves an
   unmarked directory at the name; the next run finishes either leftover.
   When the nginx checks fail and this name has an unfinished activation on
   the remote, its own untested block may be the cause: `add` first settles
   that one transaction (the same gate, lease, edge lock and proofs as an
   activation), then runs the nginx checks again. Any other failure is
   refused as before.
2. **Gate**: none of
   `/run/lock/sandbox-{hosting-caddy,edge-nginx,docker-pool}.lock` is held.
   A busy remote is refused (`tailnet_name_busy`), never waited for. A lock
   that cannot be probed counts as held. Durable jobs are not a conflict:
   tests, CI, attach and exec jobs never touch the edge, and every Sandbox
   nginx write or reload (host apply, route removal, `host destroy`'s
   certificate cleanup, certbot's deploy hook) holds the edge lock. A deploy
   hook written before 2026-11-17 reloads without it until the next public
   certificate issue rewrites the hook. The run then takes a per-name lease
   on the remote (token and expiry, under a per-name lock), so a second
   controller working on the same name is refused (`tailnet_name_busy`) until
   the lease is released or expires. Under the lease the name is inspected
   again, and every decision (ownership, upstream, certificate) is made from
   that fresh view, not from the one taken before the lease.
3. **DNS**: a DNS-only (unproxied) A record from the name to the tailnet IPv4
   in Cloudflare. The helper reads the name's complete record set (every
   type). Exactly one identical record is adopted; anything else (another
   address, a proxied record, another type, several records) is refused
   (`tailnet_name_dns_conflict`) and never changed.
   `remove` deletes only a record that `add` created. It keeps an adopted one and
   says so.
   A name exactly one label below a `tailnet_names.wildcard_parents` entry
   (`mail-x.tn.example.com` under `tn.example.com`) gets no record of its own:
   the helper makes sure one DNS-only `*.<parent>` A record points at the
   tailnet IPv4 (adopted when it is the only row and identical, created when
   absent, never changed otherwise) and that nothing else answers for the name.
   A record of any type at the name other than an identical A of its own, or
   any name below it, is refused, since either stops the wildcard answering
   (RFC 4592), except a leftover `_acme-challenge.<name>` TXT: every DNS-01
   challenge for the name runs under its lease, which this step holds, so such a
   TXT is stale and is deleted. A name more than one label below a parent is
   refused, since it would hide its covered ancestor. The name keeps its own
   certificate, so every activation and removal proof below is unchanged;
   removal deletes no DNS record and never touches the shared one. During a
   DNS-01 challenge the wildcard does not answer for the name, so on a renewal
   the inbox can be unreachable for a few minutes (plus negative caching). A
   name published before its parent was configured keeps its own record until
   it is removed and added again, or renamed. When a stack's
   `stack.mail_hostname` changes, the next apply removes the stack's earlier
   names, and their records, once the new name is published.
   One `*.<parent>` row points at one remote's tailnet address: a second remote
   using the same parent is refused (`wildcard_other_record`), so give each
   remote its own parent. The parent itself then exists in DNS, so a zone-level
   `*.<zone>` record no longer answers for the parent name, and an NS
   delegation at the parent is not detected.
4. **Certificate**: the remote generates an EC P-256 key in
   `/etc/nginx/sandbox-tailnet/<fqdn>/privkey.pem` (root, 0600) and a signing
   request; `openssl` reads and writes only through stdin and stdout. `lego`
   on the controller gets a DNS-01 certificate for it. The key never leaves
   the remote. A certificate `lego` already issued for the name is reused
   while it has more than 30 days left and the remote accepts it.
5. **Activate**: the chain and the block are installed together by the remote
   program. Under `flock /run/lock/sandbox-edge-nginx.lock` it checks the
   lease, re-checks the gate (the locks, failing closed, and
   again right before `nginx -t` and right before the reload, including
   recovery reloads),
   writes an activation journal (`written`, `tested`, `loaded`), installs
   both files through exclusive temp files and renames, runs `nginx -t` and
   reloads. A reload counts only when nginx is seen serving what is on disk:
   the remote program connects to `<tailnet-ip>:443` with the name as SNI and
   must get the installed certificate and, from
   `/.well-known/sandbox-tailnet-activation`, the block's own marker (a digest
   of the block's text, so every version of the block has its own). After a
   removal or a rollback to no block, nothing may listen, or the handshake
   for the name must present a certificate the name never had. Each leaf is
   recorded in the name's directory before any journal or chain write that
   could install it, failed attempts included; the last 64 are kept, with
   the current and previous chains. An older entry can age out because a new
   leaf is recorded only from a proven state, whose certificate is the
   current chain and is always kept. The response body
   never counts as proof of an unload. A name directory that never reached
   an activation (no certificate, history, journal or backup) needs no
   proof, since nginx cannot have loaded a block without its certificate;
   such a partial add can always be removed. Every directory the remote program
   creates or opens for writing is fsynced, with its parent, before anything is
   written below it, so a retry also settles one left by an interrupted run.
   Every block unlink is fsynced before
   anything that depends on it, such as deleting the certificates. `systemctl reload`
   succeeding is not proof, because nginx keeps its old configuration when
   it rejects a reload (a socket it cannot bind, for example), and a worker
   it respawns runs that old configuration. A failed test or reload restores the previous block and chain.
   A rerun that finds an unfinished journal settles it first (test and
   reload, or restore); a file being on disk never counts as loaded.
   The block, `/etc/nginx/conf.d/sandbox-tailnet-<fqdn>.conf` (root, 0600),
   listens only on `<tailnet-ip>:80` (308 to HTTPS) and `<tailnet-ip>:443 ssl`
   with HTTP/2. It proxies to the upstream with websocket headers,
   `proxy_buffering off` and `proxy_read_timeout 600s`, and drops any other
   Host with 444, and answers the marker path above itself. It is never a
   `default_server`. Both server blocks allow only other tailnet peers
   (`deny <own tailnet ip>; allow 100.64.0.0/10; allow fd7a:115c:a1e0::/48; deny all;`), so a container
   on the server that dials the tailnet address gets 403: Linux accepts a packet for
   a local address on any interface, and Tailscale drops CGNAT sources that do not
   arrive on `tailscale0`, so the source address is sound. The `$host` guard, the
   port-80 redirect and the marker answer before that check; none carries the
   upstream's content. The server's own tailnet address is denied too, because a
   process or host-network container on the server dials from it. Such a process can
   still reach a loopback upstream directly, so an upstream that must exclude local
   processes needs its own check. A name added
   before this rule gets it when `add` runs again with the same upstream.
6. **Verify**: HTTPS to the tailnet address must present the installed
   certificate and answer HTTP (`tailnet_name_tailnet_probe_failed`
   otherwise, after a few tries; the name stays and a rerun repeats the
   check). The public address is then probed with the name as SNI. It passes
   only on a conclusive refusal (connection refused, reset or closed, or a
   TLS alert) or on a certificate that is not valid for the name. A timeout,
   an unreachable route or any other error is
   `tailnet_name_public_probe_inconclusive`. Any certificate valid for the
   name, ours or not, is `tailnet_name_public_exposed`: the block is removed
   (the key stays) and the address probed again to report whether something
   else still serves the name (or that the follow-up check was inconclusive).
   Coverage follows the certificate's DNS SANs; the subject CN counts only
   when the certificate has none. The public address is the SSH host when it is
   public, or `--public-address`. With neither, `add` refuses
   `tailnet_name_public_probe_unavailable` before it reserves, writes or loads
   anything.

The upstream must be `localhost`, a loopback, private or tailnet IPv4 and a
port. Hostnames are refused, because nginx resolves them once at start-up.
Changing the upstream of a published name needs `--replace-upstream`.

`renew FQDN` or `renew --all` takes each name's lease first and decides
everything, including "not found" and "not due", from the remote as it is
under the lease. It reissues certificates that expire within 30 days
(`--force` reissues anyway) and activates them the same way, then verifies
again. It skips a name (`tailnet_name_not_due`) only when the remote proves
the exact bytes on disk are loaded and those same bytes passed both probes on
this controller. Otherwise a current certificate is reconciled (test and
reload) and verified without reissuing, so a name whose last verification
failed, or that crashed before verifying, is checked again. `renew --all` reports names outside today's
zones and leaves them alone. `sb remote edge` reports a tailnet certificate
that is overdue with the hint `run sb host tailnet-name renew`. Scheduling
`renew --all` from a routine is not built yet.

`remove` takes the lease and holds it until the DNS step is done; the lease
is re-proved (and extended) on the remote right before every controller-side
side effect (the DNS create or delete and the ACME issuance), so a run whose
lease expired and was taken over stops instead. Under the
edge lock and the re-checked gate it reads the block's ownership, refuses any
file in the certificate directory that Sandbox did not write (only its own
files and its exact temp names qualify), removes the block (test and
reload), then the directory, then the DNS record, recording each step. A
block already gone from disk is not taken as proof that nginx unloaded it:
unless the journal proves the loaded state, `remove` tests and reloads before
it deletes the directory or the DNS record. It
deletes the record only when the name's complete record set is exactly the
record this controller recorded (same id, type A, the tailnet address, no
proxy). Otherwise it leaves the records in place
(`tailnet_name_dns_not_owned`). The provider has no compare-and-delete, so a
change made between that read and the delete is not excluded.

Limits: the host gate is a set of checks, not a reservation. A host lock taken
between the last check and the reload is not excluded, and a
run suspended between re-proving its lease and the provider call it guards is
not fenced. The public check probes one IPv4 address from this controller; it
says nothing about IPv6 or other vantage points.

Every mutating run first checks the name's zone against today's
`tailnet_names.zones` and the zone stored in its record, before any DNS or
ACME call or remote change (`tailnet_name_zone_not_allowed`); `list` flags such names
with `zone_not_allowed`. A controller state file that does not parse is
`tailnet_name_state_corrupt`, never treated as empty.

**Configuration and the token.** The zones, the token reference and the ACME
contact live in the `tailnet_names` block of `$SANDBOX_HOME/sandbox.local.yml`
(see [sandbox-config-reference.md](sandbox-config-reference.md#tailnet-names-machine-config)).
`host tailnet-name` runs on the controller; only its fixed nginx runner uses the
registered remote transport, and the command is never dispatched to a server job.
The exceptions are `stack.mail_hostname` and `--server-held`: a stack apply that
runs on the server (joined remote, this-server stack, follow attempt), and an
explicit `--server-held` command, use the server's own `tailnet_names` block,
token reference, `lego`, ACME account and records under the server's
`$SANDBOX_HOME/runtime/tailnet-names/`. When the
server adopts a name the controller published earlier (same block, same DNS-only
record), the controller's record stays behind: do not run `remove` for that name from
the controller, which still holds the DNS record id and would take the name down.
The Cloudflare token (Zone:Read and DNS:Edit on those zones) is read through
the secrets broker. It reaches only two programs, each run through a use
profile that Sandbox defines in-process (`sandbox-tailnet-name-dns` and
`sandbox-tailnet-name-lego`, never MCP-reachable; a project profile with one
of those names is refused), with a fixed argv and the token in
`CLOUDFLARE_DNS_API_TOKEN`: the shipped stdlib DNS helper, which reads its
request from a private file and refuses redirects, and `lego`. It never
appears in argv, configuration, state, output, logs or feedback.

`lego` is pinned before it gets the token: its real path, owned by root or
you with no group/world write on it or any parent, must be in a known install
location (`/usr/bin/lego`, `/usr/local/bin/lego`, a Homebrew `Cellar/lego/`)
or match `tailnet_names.lego_sha256`, and `lego --version`, run without the
token, must report lego 5 or later. Anything else is
`tailnet_name_acme_client_untrusted`. Install `lego` on the controller
yourself (for example `brew install lego`). Controller state lives in
`$SANDBOX_HOME/runtime/tailnet-names/<remote>.json` (names, addresses, the
record id, the certificate expiry and the lease token only; each write is a
fsynced rename followed by a directory fsync, so a recorded DNS record id
survives power loss), and `lego`'s account in `$SANDBOX_HOME/runtime/tailnet-names/acme/` (0700).

**Apps that check the Host header.** nginx forwards `Host: <fqdn>`. An app
behind the name that validates Host has to allow the name itself. The Sandbox
panel's DNS-rebinding guard accepts only `*.ts.net` names today; use its own
`sb web --allow-host <fqdn>` allow-list once that lands. This command does
not change any app.

**Names published by hand.** A name already served by a hand-written block
(any file that is not `sandbox-tailnet-*.conf`) is refused by the preflight
conflict check. To bring one under this command, remove the manual block
first, then run `add`.

### Disposable remote previews

`./sb preview` creates a separate, public WordPress Sandbox instance for a
temporary branch check. It uses a generated `preview-…` instance label, isolated
Docker containers/volume, a generated subdomain below `--base-domain` (default
`hosting.public_base_domain`; unset refuses before any remote step), and an
expiry record stored only under `$SANDBOX_HOME/runtime/remote-previews.json`.

```bash
./sb preview create --remote myvps --project-dir /path/to/plugin --name fix-login \
  --ttl-hours 24 --confirm
./sb preview list
./sb preview destroy --remote myvps --id fix-login-<id> --confirm
./sb preview cleanup --remote myvps --confirm
```

On joined Tailnet remotes, all four preview actions run in the retained installed
server CLI before controller configuration or provider lookup. The server owns
`remote-previews.json` and resolves Cloudflare through its own store; no token is
forwarded from the laptop. `preview list --remote NAME` reads that server's
inventory. Without `--remote`, list still reads the controller-local inventory.
The source-staged job returns its original acceptance receipt; acceptance alone
does not mean the preview is ready. Inspect the original job's terminal result.
The installed receiver must advertise `preview.owner-cli.v1`; an older receiver
refuses before source staging, with no name-only deletion fallback.

`preview list` prints each preview's identifying fields and its `https://<domain>` address, never the saved login URL; `--remote` limits it to one remote. It does not scan those fields for secrets, so a domain or path you chose is printed as it is. `preview create --json` includes the login URL: that is how you get it.

Creation is confirmation-gated because it deploys the selected checkout, creates
one Cloudflare-proxied A record, configures a Caddy route, and starts a remote
container. Caddy supports `preview_routes`; nginx still refuses create with
`front_door_capability_unavailable`, before controller provider lookup or job
submission. That refusal does not prove preview creation works on a live target.

`destroy` and `cleanup` require the original alias/machine binding, successful
created-instance receipt/context, and current exact incarnation. The receiver
compares canonical ownership under the same lifecycle writer guard used by
ensure, runtime ensure/apply/destroy and registry writes, then holds it through
teardown and deregistration. Ordinary explicit `instance delete NAME --yes` is
still available; previews always pass the conditional options. A label, name,
expiry or legacy registry row is never sufficient authority. Legacy preview rows
remain listable and require explicit reconciliation rather than automatic deletion.
Route removal compares the generated fragment including its original incarnation
under the instance-route writer lock. DNS creation uses create-only POST, and
removal reobserves the recorded ID, address, type, proxy mode and incarnation
comment. Unknown delete/route/DNS outcomes stay fenced in the preview record;
rerunning cleanup never blindly retries them. `cleanup` only selects expired
records for these same checks; it is not a background reaper.

These are source contracts. No deployed target, including the xSpeed dev front
door, was exercised for this change. Runtime, cancellation and concurrent-writer
acceptance remain unrun.

## 6. Explicitly out of scope (Phase 1)

- **No continuous sync daemon.** Deploy is deliberate and on-demand.
- **No VPS power management.** The VPS is persistent and user-managed — sandbox never
  starts/stops/hibernates it.
- **No multi-tenant / shared VPS.** One developer per remote target. Per-user isolation
  is a separate, much larger future effort (see `docs/remote-hosting-prd.md` §6).
- **No Herd.** Sandbox's macOS-native, Docker-less runtime has no remote equivalent —
  targeting a remote with a Herd-configured project fails cleanly (spec FR-014).

## 7. Security

### Operational trust boundary

Remote execution is for trusted project, plugin, and agent-generated code only. Docker
containers and workspaces on a remote target share the host kernel and Docker daemon;
this is not a hostile-code or multi-tenant security boundary. No per-instance
deny-by-default egress policy exists. Treat every remote `deploy`, `test`, `exec`, `ci`,
preview, and hosting workflow as trusted-code execution; separate workspaces do not
provide hostile-code containment or tenant isolation.

- In HTTPS mode, the remote MCP server binds only to `127.0.0.1`; Caddy exposes it as a
  TLS virtual host. In Tailscale mode, it binds only to the VPS's Tailscale address. It
  never binds to `0.0.0.0`.
- A per-remote bearer token (minted at `provision` time) is required on every request —
  enforced via a small Starlette
  middleware wrapping FastMCP's `streamable_http_app()` (FastMCP's own OAuth-oriented
  `auth=`/`token_verifier=` mechanism needs an issuer/resource-server setup that's real
  overkill for a single pre-shared secret between one client and one server).
- SSH connection strings are stored in `sandbox.local.yml`'s `remotes:` block — gitignored
  and `chmod 0600`. They are write-only: `remote add` accepts one, but CLI and MCP output
  never reveal it. The bearer token is also stored there; it is never shown, returned,
  stored in service metadata, or passed on an argument list.
- Remote streamable-HTTP is owned by `sandbox-mcp-remote.service`, a systemd user
  service with an owner-only environment file. It is restartable and reboot-recoverable
  only when user lingering is enabled. Sandbox refuses wildcard/public listener binds.
- A remote stop controls only the proven Sandbox service unit. Sandbox never scans or
  terminates generic streamable-HTTP processes by their command-line flags.

### Who made each control request

When the control service binds to a Tailscale address, it records each authenticated
request in `$SANDBOX_HOME/runtime/logs/control-access.jsonl` (mode 0600, rotated at 10 MB
with three old files kept). Each line is JSON with the UTC time, Tailscale login, device
name, HTTP method, path, status and, for an MCP tool call or a job read, the name of the
tool or command:

```bash
tail -n 20 ~/sandbox/runtime/logs/control-access.jsonl
```

Tokens, headers, request bodies and tool arguments are never written. The login comes from
`tailscale whois` and is cached for a minute. This is attribution only: the bearer token
still decides access, and a failed lookup serves the request and records `unknown` with a
short `reason`. Records are written in the background and may be dropped under extreme
load. Public HTTPS mode records nothing, because the client it sees is the proxy.
Whether someone reaching the machine through Tailscale machine sharing resolves to their
own login has not been verified.

### Optional Tailscale SSH

Off by default and separate from the control connection. It takes port 22 on the server's
Tailscale address only; normal SSH on other addresses keeps working.

```bash
./sb remote tailscale-ssh status myvps --json
./sb remote tailscale-ssh enable myvps --json            # report only
./sb remote tailscale-ssh enable myvps --confirm --json
./sb remote tailscale-ssh disable myvps --confirm --json
```

`enable` needs passwordless `sudo` for `tailscale set` on the remote. It leaves the
registered SSH target alone and then tries a non-interactive login. Tailscale's default
rule uses `check`, which waits for a browser and so cannot work for automation; `login:
denied` means the tailnet policy needs an `accept` rule for this user and no `check` rule
matching the server. With `accept`, any device signed in as that Tailscale user gets a
shell with that account's full rights, so this does not replace restricted SSH keys. `login:
unknown` means the check could not reach a conclusion, usually a network problem, and no rule
change is implied. Avoid running `enable` while a session to the Tailscale address is open, as
it may hang. If the remote's registered SSH target is a Tailscale address or `.ts.net` name,
`enable` and `disable` refuse with `tailscale_ssh_target_on_tailnet`, because the change would
disturb the connection carrying it. A target that is an SSH config alias for such an address is
not detected.

### Sharing a remote with everyone on the tailnet

For a remote whose control connection is Tailscale, every node on the tailnet may use
it by default, with no token to hand out. Removing someone from the tailnet removes
their access. The owner can restrict it to the token with `tailnet-access disable`.

```bash
# Owner, on the controller that provisioned the remote:
./sb remote tailnet-access status myvps --json             # on unless disabled
./sb remote tailnet-access disable myvps --confirm --json  # token only
./sb remote tailscale-ssh enable myvps --confirm --json    # deploys use Tailscale SSH

# Each teammate, on a machine signed in to the same tailnet:
./sb remote join myvps alim@myvps.tailnet-name.ts.net --json
```

`tailnet-access` writes `$SANDBOX_HOME/runtime/control-access.json` on the remote over
SSH (mode 0600); with no file, member access is on. The control service re-reads it when
it changes, so no restart is needed. A file that is malformed, a symlink, another user's
or writable by others means off. A service older than this feature admits only the
token: `members: refused` while the setting is on means
`./sb remote service migrate myvps --confirm` is due, and migrating an existing Tailscale
remote turns member access on. The service then
admits a request without the token only when it arrives on its tailnet address and
`tailscale whois` resolves the caller; the owner's token keeps working. Callers are
recorded by Tailscale login in `runtime/logs/control-access.jsonl`. Public HTTPS
remotes never admit tokenless requests.

Every route (`/mcp`, `/diagnostics`, `/inventory`, `/resources`, `/wp-cli`, `/job-read`) first
checks what a web page could send, before the token or the tailnet address: the `Host`
must be the service's bind address (or its `--public-url` host, or loopback), an
`Origin`, when present, must be that same origin (an empty one is refused), and a POST
must have the media type `application/json` (parameters such as `charset` are fine).
A repeated `Host`, `Origin` or `Content-Type` header is refused. Otherwise the service
answers 421, 403 or 400. A page opened on a tailnet machine therefore cannot drive the
service, through DNS rebinding or a plain cross-site POST. The CLI and MCP clients
already send these headers. The check runs in the remote service, so upgrading only the
controller protects nothing: run `sb remote service migrate`.

`join` refuses an address outside the tailnet, never overwrites an existing
registration, checks that the control service admits this machine, and makes one
non-interactive SSH login that records the server's Tailscale SSH host key. It then
registers the remote with no token. A joined remote cannot be provisioned without
`--force`, because provisioning reinstalls the control service and locks out every other
controller. Migrate and service start or stop stay with the owner, who holds the token.

Deploys log in over Tailscale SSH as the server account, so the tailnet policy needs an
`accept` rule for members, for example after tagging the server `tag:sandbox`:

```json
{"action": "accept", "src": ["autogroup:member"], "dst": ["tag:sandbox"], "users": ["alim"]}
```

No `check` rule may match the server. Every member then gets a shell with that account's
full rights, the same access the token gives.

### Web dashboard over Tailscale

`./sb web` listens on `127.0.0.1` unless told otherwise. To use a server's own dashboard
from your other devices, run it on that server with `--host tailscale`. It then listens on
the server's tailnet IPv4 address only, so nothing is opened on the public address.

```bash
./sb web --host tailscale --port 8780 --exact-port
# open http://<server>.<tailnet>.ts.net:8780 from any device on the tailnet
```

Record that address on your machine once with
`./sb remote set-panel NAME http://<server>.<tailnet>.ts.net:8780`. `sb host stack list
--json` then gives each stack's page as `panel_url`; without it, `panel_url` is null.

On a server where `sb remote provision` installed the control service, the dashboard's
remote list starts with **this-server**: the same apps, containers, jobs, memory, disk and
storage view a controller gets for this remote, built locally from the same code as the
control service's `/inventory`, so it needs no control token. A registered remote named
`this-server` takes its place.

There is no login. Every device on the tailnet gets full control: a shell in any
container, stop, reset and delete, and instance login links. Restrict who can reach the
port with tailnet access rules. The dashboard accepts a request only when it comes from
this machine or a Tailscale address, uses an IP, `localhost` or `.ts.net` host name, and
carries no `Origin` other than the dashboard itself (or, from this machine only, a
loopback address, as the desktop app's proxy sends). This stops a web page open in your
browser from driving it. The address check is not proof of tailnet membership on its
own, since `100.64.0.0/10` is also shared carrier address space. Membership rests on
the dashboard listening only on the tailnet address and on Tailscale's own firewall rules,
which on Linux drop that range unless it arrives on the Tailscale interface. Do not run it
this way on a host where Tailscale's firewall rules are turned off.

`--host` takes any IP literal and can be repeated to listen on several addresses with one
port. The wp-admin snapshot bridge that `sb up` starts on port 8765 listens on `127.0.0.1`
and, on Linux, on the Docker default bridge gateway (normally `172.17.0.1`), which is what
containers reach as `host.docker.internal`. It never listens on every address. Docker
Desktop forwards `host.docker.internal` to loopback. If the gateway can't be read, the
bridge stays on loopback and containers on Linux can't reach it. If you start `sb web` on
8765 yourself before `sb up` on Linux, add `--host 127.0.0.1 --host 172.17.0.1` so
containers can reach it. Use another port for a tailnet dashboard on a host that also runs
the bridge. Put it behind `tailscale serve` only if your setup keeps the browser's `Host`
and `Origin` intact; listening on the tailnet address directly needs neither `sudo` nor
`tailscale serve`.

To reach it under your own name, such as an HTTPS proxy on the server's tailnet address
that forwards to the dashboard with the browser's `Host` intact, list that name with
`--allow-host` (repeatable):

```bash
./sb web --host tailscale --port 8780 --exact-port --allow-host sandbox.example.test
```

A listed name passes the host check only while the dashboard listens on a tailnet
address; on loopback or any other address the flag is ignored and a warning is printed.
A request under a listed name must carry no `Origin` or exactly `https://<that name>`, so
a cross-site post with a listed `Host` is still refused. Unlisted names keep getting 403.
`X-Forwarded-Host` and other forwarding headers are never read. The proxy itself must
listen on the tailnet address only, since every request it forwards arrives from this
machine.

#### Stacks and hosted sites

The **Stacks & sites** page (`/hosting`, data at `GET /api/hosting`) is read-only. It lists
every `sb host stack` with one row per server created for it, plus the projects hosted with
`sb host apply` without a stack. Each row is a link, with its state, its health and the
ref it was built from. In `GET /api/hosting`, each stack and target row, and each lifetime row that has a card,
carries `page_path`, the panel path to link to (`/hosting/<segment>/<slug>` for a stack,
the `/hosting#...` card anchor otherwise). `key` is an identity, not a path: a stack this
server records itself has `key` `<remote>/<slug>` but lives at `/hosting/this-server/<slug>`.
The stack page also accepts the row's `remote` name in place of `this-server`, but only
when that name matches exactly one such stack; it then replaces the address with the
`this-server` path. A controller record of a remote with that same name takes
precedence. Shared stacks shown on a stack page are looked up by exact segment only. A stack also shows its slug, project, branch, commit, template
path, last apply (status, time and request id), its Mailpit upstream and named
ports, and its created time. **Open inbox** appears only when this server has one
managed tailnet HTTPS name for that exact `127.0.0.1:<mailpit-port>` upstream. The
link opens `/mail/`. A bounded local read-only privileged helper projects the existing Sandbox-owned nginx block,
public certificate and activation journal; it never reads a private key or probes
the inbox. The managed activation must match the current block/certificate bytes, and the certificate must
cover the name and be unexpired, and the loaded journal must match the exact
block/certificate bytes. This is retained activation evidence, not a live health
check. Missing, unmanaged, incomplete, changed or ambiguous records show an
unavailable reason beside the upstream. Controller-only stacks show unavailable;
a remote name or hostname pattern never establishes access. The managed name
must bind the same tailnet IPv4 as the panel listener; a loopback-bound panel
cannot establish this scope and shows access records unavailable. Discovery does not
provision names or repair certificates. A TTL appears once stacks have one. The page has no actions.

A hosted site without a stack has no ports Sandbox allocated, so its Mailpit upstream
comes only from its manifest. Declare the fixed loopback port its own Compose publishes
on the environment:

```yaml
environments:
  production:
    ports:
      mailpit: 8026   # the host side of "127.0.0.1:8026:8025" in your Compose file
```

`ports` maps 1 to 32 names (a lowercase letter, then lowercase letters, digits and
hyphens) to distinct ports from 1 to 65535. A port in a range Sandbox allocates
(18000-18999 for targets and stacks, 19000-19999 for a side-loaded revision during
apply, 21000-21999 for login gates) is refused. A rendered stack manifest cannot use
it, because its ports come from `stack.ports`. Sandbox does not publish, reserve or
probe these ports. The next `sb host apply` copies them into the target's
`summary.json`. Once the server runs a Sandbox with this support (an older server's
panel ignores the field), the site's card shows its Mailpit upstream with the
same **Open inbox** rules as a stack: one managed tailnet name for that exact upstream
(`sb host tailnet-name add --remote R <name> --upstream 127.0.0.1:8026`), a matching
activation, a valid certificate and the panel's tailnet IPv4. Without the declaration
the card has no Mailpit field, even when a managed name or a hostname looks like the
site's inbox. A pinned stack port (`--port mailpit=N`) or a Sandbox instance's Mailpit
port can still equal a declared port, so every claim on the server is counted: when two
stacks, sites or instances claim the same Mailpit upstream, no row links it
(`shared_port`). A declared port links only when every claim could be read: if a
target summary on the server is unreadable, the target scan was truncated or the
instance registry could not be read, the card reports `claims_unverified` instead. On
a controller the declared port is not recorded,
so a controller-only hosted site shows no inbox.

On a server it is built only from files on that server:

- `sb host apply` writes `runtime/hosts/<project>/<environment>/summary.json` under the
  remote's `$SANDBOX_HOME` when an apply starts, succeeds and fails. The file holds only
  the fields above, never a secret value or a secret key name, and the target's
  `environment.env` is never read. Writing it is best-effort and never fails an apply.
  A target applied before this existed is listed by project and environment until its
  next apply.
- `sb deploy --remote R --ensure --expose --domain wp-<slug>.<zone> --stack <slug>`
  lists that WordPress site under the stack. Before any remote effect it refuses when
  `--expose` is missing, the slug is malformed, or the controller has no such stack on
  `R`. After a successful deploy it writes `runtime/stack-sites/<slug>/<hostname>.json`
  on the remote and adds the site to the controller's stack record, which `sb host
  stack up` keeps. A site deployed without `--stack` whose hostname is
  `<prefix>-<slug>.<zone>` (the zone of the stack's own hostnames) shows under the stack
  labelled "matched by name".

On a controller the same page is built from the controller's stack registry and hosting
state, labelled with each remote. There, route modes are not recorded, so every hostname
is shown as served.

Health is one HTTPS `GET` per hostname at most once a minute (a 4-second timeout, no
redirects followed, no credentials sent), shared by every viewer of one `sb web`
process and capped at 64 hostnames per round. The page never waits for it: rows show
"checking" until a result arrives. Only hostnames from Sandbox's own records are probed,
never wildcards and never anything a request names. A hostname that is tailnet-only,
such as a `mail-<slug>` route, reads "unreachable" from anywhere outside the tailnet.

Stack cards link to `/hosting/<remote>/<slug>`. The page lists the stack and its
direct `stack.uses` references, with shared labels, recorded inbox names and revision
evidence. Missing references and inbox names show setup guidance. Relationship
expansion stops after one level.

Templates may use stack placeholders in `share.hostname`, named autologin entry
hostnames and magic-link `request_origin`, `link_origin`, `link_pattern` and
`required_params` values. Substitutions in `link_pattern` are regex-escaped literals;
numeric regex quantifiers are preserved. Other autologin fields still reject
placeholders. For example, `share-{slug}.example.test` gives each rendered stack its
own gate hostname. These template changes create no live route until apply.

The controller page's WordPress admin action posts exactly `{remote, stack}` to
`/api/hosting/sign-in` with the panel's same-origin guard. For a recorded stack it
takes the same lock-free path as `sb host login-url --name` (decision 0011, above). A missing WordPress
autologin declaration, inaccessible private route or unavailable remote refuses the
action. Controller panels require the rendered stack manifest. Server panels use
the separate admitted owner-local target path described in
[owner-panel sharing](owner-panel-sharing.md), including its installation prerequisites.
The browser accepts only a successful response with a one-time WordPress fragment
URL and typed expiry/user metadata. Invalid, failed or unparseable responses never
navigate the new tab or display returned response details. An unconfirmed response
does not trigger a retry. This response validation adds no owner-local execution
authority; the owner-local admission and writer boundary applies separately.
Unavailable actions show declaration, manifest, private-gate or controller guidance
on both own and Shared stack sections before a click. The operation repeats these
checks at mint time. Named CLI login also refuses a manifest whose project or
environment no longer matches the recorded selection.

WordPress sign-in tokens travel in URL fragments, then the opener submits them by
POST. Only hashes enter a WordPress database option. Mint and consume serialize on
a database advisory lock; at most eight unused links remain, and overflow discards
the oldest. Reinstalling the generated mu-plugin preserves the option. The panel
opens a new tab for the one-shot no-store result and keeps it out of polling state
and browser storage. No GET or list operation mints a sign-in.
Consumption requires an Origin matching WordPress's configured home origin and
rejects a foreign Fetch Metadata site value. Missing Origin is refused; opening
the fragment link in a browser supplies the supported same-origin form POST.
The opener uses `Referrer-Policy: same-origin` so browser form submissions retain
their Origin while cross-origin requests receive no referrer. The script removes
the fragment before submitting; request URLs and referrers contain no token.

The host pages count hosted targets apart from Sandbox instances. The host inventory
(`/inventory` from the control service, and **this-server** in `sb web` on a server) has a
`hosted_targets` block: one row per target under `runtime/hosts/`, with its stack slug,
last apply status and the containers named `sandbox-host-<project>-<environment>-*`
(the longest matching Compose project wins). Those containers count toward their target,
not toward any instance or the unattributed list. Each row links to its card on
`/hosting`. On a server, `/host/local` shows the same rows. A controller sees them for a
registered remote only after `sb remote service migrate` installs this code there.

**Lifetimes.** Every stack and hosted target on `/hosting` shows its spec 077 lifetime record:

- lifetime (`temporary`, `hosted` or `permanent`), owner label, and expiry with time left;
- `canonical`;
- whether server cleanup may remove it now, and why (`expired` or `merged`);
- `state` (`active`, `reaping` or `reaped`) and `extended_count`.

A "Lifetimes" list at the top of the page orders them temporary first, then hosted, then permanent, with unclassified targets last. Within temporary, reapable copies come first, then the soonest to expire. Several copies of one branch are separate rows, each with its owner. A record with no card of its own is still listed.

Where the lifetimes come from:

- On a server, the panel reads `runtime/target-lifetimes/*.json` through `Store.peek` in `hoststore.py`. It takes no lock, writes nothing, skips symlinks, and reads at most 500 files of 256 KiB each. Validation and eligibility use the store's own rules.
- On a controller, it runs `sb host stack list --remote R --json` for each remote its records name. The result is cached for 60 seconds, the fetch runs in the background, and the page never waits for a remote. Until the first result arrives the lifetime reads "loading". An unreachable remote reads "unknown" and is reported as partial.

A target with no record, or with a record that is unreadable, partly written, oversized or invalid, reads "unclassified, protected". It is never shown as reapable. The panel has no classify, TTL or reap control.

The host pages' hosted apps table shows the same lifetime, owner and time left, ordered the same way. Each row's lifetime is built by the host itself into its inventory. A stack target with no `summary.json` takes its stack name from the lifetime record.

**Last apply.** `summary.json` records the outcome from the apply's delivery record:

- `succeeded`: delivery is complete.
- `unverified`: the apply executed, but delivery stayed incomplete or unknown. The reason is kept, for example `required_evidence_missing` when the project declares no source revision. The panel shows "applied · delivery unverified (required evidence missing)".
- `failed`: execution failed or delivery failed.

A target without a summary reads "applied before tracking", not a bare "not recorded".

**Landing page and sidebar.** On a server with hosted apps, `/host/local` leads with them: their count and a list linking to their `/hosting` rows. The two kinds are labelled "Sandbox dev instances" and "Hosted apps (sb host apply / stacks)". With no dev instances, the page hides the "New instance" prompt and the footer hides "Start all" and "Stop all". Those buttons act on dev instances only. The sidebar shows the dev instance count and the hosted app count. A host's resource page titles its instance table "Sandbox dev instances on this host". CPU figures are labelled as a point-in-time sample from one `docker stats` read.

## 8. CLI + MCP surface

See `specs/014-remote-vps-hosting/contracts/cli-and-mcp.md` for the full flag/JSON-shape
reference. Summary:

| Command | Purpose |
|---|---|
| `./sb remote add <name> <ssh_url>` | Register a VPS target |
| `./sb remote list [--project-dir DIR]` | Show configured remotes + reachability + provisioned status; with `--project-dir`, mark the remote that project selects |
| `./sb remote provision <name> --control-host <host> --confirm [--upload-timeout <seconds>]` | Fully automated install + start the remote MCP server over public HTTPS |
| `./sb remote provision <name> --control tailscale --confirm` | Same, but use Tailscale instead of public HTTPS |
| `./sb remote service status <name> --json` | Read-only owned-service, listener, and recovery evidence |
| `./sb remote service <name> --json` | Read-only status shorthand; equivalent to `service status <name>` |
| `./sb remote service migrate <name> --plan --json` | Read-only systemd service migration plan |
| `./sb remote service migrate <name> --confirm --json` | Stage the current Sandbox runtime, then install the protected owned service after explicit confirmation |
| `./sb remote service stop <name> --confirm --json` | Stop only the selected proven service unit |
| `./sb remote up` / `down <name> --confirm` | Legacy-compatible lifecycle entrypoints; planning is the default and migrated remotes use the owned service |
| `./sb remote remove <name>` | Forget locally — never touches the VPS |
| `./sb remote network-range propose\|list <name> [--json]` | Read-only development-range proposal, or the recorded ranges and allocations (spec 063) |
| `./sb remote network-range assign <name> --cidr <cidr> [--subnet-prefix N] [--confirm]` | Plan, or with `--confirm` record, a development range on the remote |
| `./sb deploy --remote <name> [--deploy-timeout <seconds>]` | One-way, on-demand push of local state to the VPS with a bounded Git push budget |
| `./sb deploy --remote <name> --ensure --expose [--domain <host>] [--alias <host>]... [--prune-routes] [--stack <slug>]` | One-shot deploy, boot/refresh and non-destructively reconcile the remote WP instance, activate the plugin, and expose a public HTTPS URL (plus any alias hostnames); `--stack` lists the site under that `sb host stack` in the web panel |
| `./sb delivery inspect --project-dir <dir> --remote <name> (--environment <env> \| --label <label>) [--operation-id <id> \| --request-id <id>] [--observe] [--limit 1..50] [--cursor <token>] [--json]` | Read the executing controller's bounded delivery history; default is recorded-only, while `--observe` adds current read-only evidence |
| `./sb wp --remote <name> --project-dir <dir> --timeout <seconds> -- <wp args...>` | Run bounded WP-CLI against that project's existing deployed WordPress instance through authenticated control HTTP; request/unit/live runtime digests and stable non-symlink deploy identity must match; host-file staging command families are refused; timeout or output overflow is nonzero unknown; no workspace creation, generic exec, SSH fallback, or automatic retry |

MCP tool:
`remote_deploy(project_dir: str, remote: str, ensure: bool = True, expose: bool = True, domain: str | None = None, plugin_slug: str | None = None) -> dict`.
It mirrors `run_tests`/`run_plugin_check`'s calling convention and returns `instance`
plus `url` when exposure succeeds.

The current `remote_deploy` wrapper has the existing parameters shown above. The
Feature 054 contract calls for equivalent optional request identity and
verification-timeout fields in that wrapper; source integration for those MCP
fields is still pending. Do not treat a documentation example as proof that an
installed remote controller accepts them.

The Feature 054 MCP diagnostic is `delivery_inspect(project_dir, remote,
environment=None, label=None, operation_id=None, request_id=None,
observe=False, limit=10, cursor=None)`. It shares the CLI serializer and
returns `ok=true` when the query was serviced, not when delivery succeeded.

`delivery inspect --remote` selects a scope in the executing controller's
retained history. It does not dispatch inspection to the registered server.
`--name` and `--target` likewise resolve this controller's hosting records.
A missing local record therefore does not prove that a server-owned delivery
is absent. Source publication does not copy that delivery history back.

The existing fixed server CLI job mechanism can execute commands on the owner,
but returns a durable job acceptance receipt and stages source. It is not the
synchronous, recorded-only delivery projection promised by this diagnostic.
The remote host-target inspector also requires successful apply and running
container evidence, so it cannot supply the scope for interrupted deliveries.
The separate `delivery inspect --server-owned --remote NAME` path now supplies
an exact owner-bound read in candidate source. Select one `--name`, `--target` or
`--original-job-id` and one `--operation-id` or `--request-id`. It requires the
installed `delivery.inspect-exact.v1` capability and refuses missing retained
bindings without staging a checkout or submitting a job. See
[the closed delivery read contract](server-owned-delivery-inspection.md).
This source change is not installed/runtime acceptance; neither exec recovery nor
lease release supplies delivery inspection authority.

`host stack repair-source --remote NAME --name STACK --repair-source deployed`
provides a separate guarded source-only plan/confirm operation. Confirmation needs
its exact `--repair-plan-digest`; it preserves the manifest and retained orphan,
and never applies or releases a host lease. See
[rendered source custody and repair](rendered-checkout-lifetime.md).

`remote service status` checks the selected unit's non-secret ownership marker and
runtime revision, expected bind/port, systemd activity/enablement, user linger, local
listener scope, and an authenticated `/mcp` probe. Its JSON evidence includes the
current `local_runtime_revision`, an `installed_runtime_revision` only when the
selected unit declares a valid non-secret digest, and `runtime_revision_state`
(`match`, `mismatch`, `unavailable`, or `unknown`). A configured service record is
not treated as proof of the installed revision. It treats unavailable evidence as
degraded; it never reads a credential into command arguments or output.
The systemd and login-session calls are individually time-bounded. Status also reports
`probe_state` (`complete`, `partial`, or `unavailable`) and a stable `probe_error`
when the bounded SSH observation cannot finish. Confirmed service lifecycle changes
refuse incomplete evidence before source upload or service mutation.

When an older PID-file-managed MCP process is detected, confirmed migration proves that
exact process's PID, working directory, bind, and port before handing it off. If the
new unit cannot start, its prior files are restored and only that proven legacy process
is restarted. No generic process search or termination is used.

### Runtime compatibility, strict mode and pins (spec 061)

Several controller checkouts can share one remote. Each Sandbox runtime
declares a control-protocol range (`sandbox/remote_runtime/protocol.py`):
the version it speaks and the oldest it still serves. Migrate writes it into
the unit as `SANDBOX_REMOTE_MCP_CONTROL_PROTOCOL=<spoken>:<oldest>`, and
`remote service status` reports `control_protocol` (local and installed) and
one `compatibility` verdict. A change to the payload keys the transports and
their remote programs exchange must bump the spoken version:
`tests/test_remote_runtime_protocol_shapes.py` compares those keys with
`sandbox/remote_runtime/control_shapes.json`, and after a bump
`python -m sandbox.remote_runtime.shapes --write` records them (it refuses
changed keys under an unchanged version). The fingerprint covers keys inside
Python programs embedded as strings (single-line or not) and one counted
signature per dict literal naming the payload it builds: the enclosing
function, the binding (assignment target, `callee(arg=)`, `callee(index)` or
`return`, numbered `#2`, `#3` in source order when a function has several such
sites) and the full path of dict keys down to the literal. Moving a key between
payloads, including between a request's and a response's nested `source`,
exchanging keys, or dropping a field from one of several identical payloads
also counts. A field written into a payload after it is built
(`request["k"] = v` or `request.setdefault("k", v)`) gets its own counted
`scope:payload[k]=` signature, so moving that write to another payload counts
too. Every read chain (`evidence["index"]["generation"]`, `.get`, `.pop`)
records its key path without the root variable (`scope:read[index][generation]`),
so moving a read between a nested and a root response path counts while a local
rename does not. The guard covers both sides: the transports and the programs
they ship, and the installed runtime's producers of the responses they read
(`shapes.RUNTIME_PRODUCERS`: the `sb workspace` and `sb job-*` handlers and the
services and records they serialize, the job registry and the checkout
materializer), so renaming a field in, say, the workspace record's `index`
needs a protocol bump too. Receipts whose keys come from elsewhere (a job
snapshot's columns come from the registry schema, a materialization refusal's
`detail` from a helper) are also sampled: `sandbox/remote_runtime/receipts.py`
runs the real producers against a throwaway home, with every child record a
job receipt can carry seeded (process, heartbeat, output, metrics, artifacts,
compatibility differences) and a ready workspace's status with its full
deployment proof sampled, and records each receipt's
key paths as `receipt:<name>` (manifest format 10). The remote entry points are
derived, not listed: a test fails when a transport invokes a `python3 -m
sandbox.*` module or an `sb` command whose handler is not a runtime producer.
The pin program is
not part of it: the installed runtime never runs it, and pin records are
versioned by `pins.SCHEMA` instead.

| Verdict | Meaning | Admitted |
|---|---|---|
| `compatible` | the installed runtime serves this controller's protocol | yes, at any revision |
| `protocol_newer` | this controller speaks a newer protocol than the runtime | only for remote jobs and joined `host` commands whose payloads are unchanged |
| `protocol_too_old` | the runtime no longer serves this controller's protocol | no |
| `exact_only` | the unit declares no protocol (written before 061) | only at the same revision |
| `unknown` | installed state could not be established | no |

A runtime one or more protocols behind still serves a command when nothing that
command sends has changed since. This covers remote jobs and workspaces, and, on
a joined remote, `host exec` and the `host` commands that run on the server
(`stack`, `apply`, `plan`, `status` and others). See decisions
[0014](decisions/0014-per-verb-protocol-minimum.md) and
[0030](decisions/0030-server-cli-protocol-minimum.md).

A refusal says which side is older, gives the runtime revision and control
protocol of both, and names one command. For an older remote that is
`./sb remote service migrate NAME --plan`, which changes nothing. When this
checkout is the older side, update it: a migrate would put the older runtime on
the remote. `./sb remote service status NAME` also works while the runtime is
refused.

Workspace preflight, hosted apply eligibility, hosted recovery and server
capture, Postgres recovery and host memory all consume this verdict, so a
different revision that speaks the same protocol is accepted. Checks that bind
a remote-written artifact to its runtime (deployment receipts, delivery
traces, staging helpers) stay exact-revision.

**Strict mode** (`--strict-runtime` anywhere on the command line, or
`SANDBOX_STRICT_RUNTIME=1`, which also applies to every tool call of a local
MCP server started with it) requires the exact installed revision, as before
061, and registers a visible pin on the remote before acting. A pin lives at
`<remote SANDBOX_HOME>/runtime/remote-pins/<holder>.json` (directory 0700,
file 0600), names the holder (`h-` + 16 hex derived from this machine's
Sandbox home and the checkout path), the checkout path, the revision, a
purpose and an expiry (one hour, renewed by each strict call, at most four
hours). A refused strict call registers nothing; an unreachable or
unwritable pin store fails closed with `strict_pin_unverifiable`. After
registering, the strict call re-reads the installed revision; if the runtime
was replaced in the meantime it releases the pin and refuses with
`strict_requires_exact_revision`. A remote holds at most 64 pins: registering
a new holder past that is refused (`pin_capacity_reached`, so the strict call
fails closed), and a pin list longer than that is reported as unavailable
rather than cut short.

```sh
./sb remote pin list NAME [--json]
./sb remote pin release NAME                      # this checkout's pin
./sb remote pin release NAME --holder H --break-pin H   # another controller's
```

`remote service migrate NAME --plan` lists `would_break_pins` (every unexpired
active pin at a revision other than the one being installed) and the protocol
range the target serves. A confirmed migrate re-reads pins before any write and
refuses with `remote_runtime_pins_unacknowledged` unless each such pin is named
with `--break-pin HOLDER`; acknowledged pins are marked broken (by whom, when)
only after the install completes. A strict caller whose pin was broken is
told who broke it. If pins cannot be read, a confirmed migrate refuses with
`remote_runtime_pins_unavailable`.

The pin check and the install are one transaction. Every install path
(`remote service migrate`, `remote up --confirm`, `remote provision`) goes
through the shared installer, whose single remote install command runs under
`pins.INSTALL_GATE`: it takes the exclusive pin lock
(`remote-pins/.lock`, the same flock every pin program takes, including the
ones older controllers send), re-checks every binding pin, and keeps the lock
until the install process itself exits. So no pin can be registered between
the check and the end of the install (a registration waits, and a strict call
fails closed with `strict_pin_unverifiable` if the install outlasts its
bound); a second install, from any checkout, is refused with
`runtime_replacement_in_progress` after a 20-second wait; and a dropped SSH
connection releases nothing, because the gate ignores hangup and holds the
lock until the install or its rollback finishes on the remote. Processes the
install leaves running do not inherit the lock. A live
`remote-pins/.replacing.json` fence written by an earlier revision of this
program is still honoured until it expires. `remote up` and
`remote provision` take no `--break-pin`, so they refuse over any binding pin;
migrate is the path that acknowledges pins.

**Side-by-side releases.** Each runtime revision is installed into its own
directory, `$HOME/sandbox/releases/<runtime-revision>/`, with its own virtual
environments (`sandbox/remote_runtime/releases.py`). The install runs in two
parts inside `pins.INSTALL_GATE`:

1. **Prepare, with no lock held.** The staged tree is verified (owner, modes,
   receipt with exact source SHA, archive digest and runtime revision), moved
   to `releases/<rev>` and built there: CLI venv and MCP venv, plus the image
   staging helper provisioned from that release's own tree (`--source-root`).
   The browser tools venv (`runtime/.venv-tools`) stays shared across releases. A venv bakes its absolute path, so a release is built in
   place and marked complete (`.release.json`) last. A complete release of the
   same revision is reused. The revision hashes every shipped file the runtime
   can use, named by top-level path in `HASHED`
   (`sandbox/services/runtime_revision.py`); docs, tests and other unused paths
   are listed in `NOT_HASHED`. Prepare refuses a staged tree with a path in
   neither list, or whose files do not hash to the named revision. A release
   records the files it shipped (`.release-files.json`), so files added to it
   later do not count. Reusing a release first puts back any shipped file that
   was changed in it; skills edited on the remote with `sb skill` are kept. The old service keeps serving and jobs keep being
   admitted for the whole build.
2. **Switch, under the locks, for seconds.** `current` is flipped to the new
   release by a rename over the symlink (`previous` keeps the old target), the
   unit and credential file are written, and the service is stopped and
   started. `sb-src` stays as a compatibility symlink to `current`, so
   routines, hosted helpers and SSH submissions that run `sb-src/sb` keep
   working. A failure flips `current` back and restores the old unit.

After a successful switch the release keeps a copy of its unit, source receipt
and owner origin record, and releases beyond `current`, `previous` and the last
3 activated are removed unless a live process runs from them (cwd, command
line or a mapped file under the release directory) or an unfinished job was
admitted with them (its `release.json`; with the job registry unreadable,
every named release is kept). A release is renamed to `releases/.gc-<name>`
before it is deleted, so nothing ever starts from a half-deleted tree. The same cleanup removes
upload staging directories (`$HOME/sandbox/.sb-src-stage-*`) older than three
hours (above the longest allowed upload) that no live process uses; prepare
renames the stage it builds, so these are left only by interrupted or
pre-release installs.

`sb remote service releases NAME` lists the layout, `current`, `previous` and
every release. `sb remote service rollback NAME --plan|--confirm` flips
`current` back to `previous` and restores that release's recorded unit and
receipts; running it again flips forward. Rollback takes the same gate (pins,
job check) and builds nothing.

**Converting an existing host.** The first install onto a host whose `sb-src`
is still a plain directory converts it: `current` is pointed at the new
release, a symlink to `current` is exchanged with the old directory
(`renameat2` `RENAME_EXCHANGE`, so `sb-src` is never missing), and the old tree
is filed as `releases/<old-unit-revision>` with its unit and receipts, so
`rollback` can return to it. A failed conversion exchanges the directory back
into place. `activate` records each step it takes and undoes them itself when
a later step fails, so a failure leaves either the old layout or a recorded
state the install rolls back.

A controller older than this change cannot migrate a converted host: its
install requires `sb-src` to be a plain directory and fails with a generic
error. Use a controller at or after this change.

**Unfinished jobs.** Job supervisors start in their own transient
`systemd --user` scope (`sandbox/jobs/scope.py`, the follow-attempt pattern:
a probe first, `env -u` for any manager variable it had to add) and run from
the resolved release directory they were admitted with. A service restart
therefore no longer kills or swaps the runtime under them, and the new service
needs nothing to adopt them: each supervisor already owns its registry row,
lease, heartbeat and output. A job still running from a retained release keeps
its own server-cli owner identity (`_retained_release_revision` in
`sandbox/application/server_cli.py`), so its checks and nested submissions keep
agreeing with the revision it was bound to. A launcher inside a service
cgroup with no working scope refuses the launch rather than lose the job.

So the gate refuses with `remote_jobs_active` only over jobs a restart could
still kill:

- **Release layout** (`sb-src` is a symlink): only a job whose supervisor
  still sits in `sandbox-mcp-remote.service`'s cgroup.
- **Old layout** (the one-time conversion): every job that is `accepted`,
  `running` or `cancelling`, as before.

The gate makes its check under the registry's write lock (`BEGIN IMMEDIATE`).
In the release layout, when both `sb-src` and the running service's own release
(its working directory) launch supervisors in scopes (`sandbox/jobs/scope.py`
exists), it releases the lock right after the check, so admission never pauses.
A job accepted in the moment before the old service stops can still lose its
launch (`systemd-run` has not yet left the service's cgroup); any process
running a job command then fails it as `supervisor_launch_failed` once it has
had no supervisor for 120 s, freeing its slot, so a replay reports that
outcome instead of `accepted`. A server exec holding its own stdin is exempt until its
`server_cli.absolute_deadline_at`: it waits, accepted and without a supervisor,
for a slot, and fails itself on timeout or signal. The unit's `TimeoutStopSec=30` bounds the hold
on hosts that still take it.
Otherwise (the old layout, or a retained pre-scope release) it holds the lock
until the old service is stopped, so no job is admitted between the check and
the restart; a submission then waits on the lock (`JobRepository`'s 5-second
busy timeout) and can fail as `server_cli_acceptance_unknown`, safe to replay
with the same request id. Holding the lock through the stop once failed a
running supervisor's registry write with `database is locked` (xspeed-dev,
2026-11-17); supervisors now wait up to 60 s on a busy registry
(`SUPERVISOR_BUSY_TIMEOUT_MS` in `sandbox/jobs/supervisor.py`).

Supervisors and detached exec-container sweeps open the existing registry
without a migration write. The retention pass searches for old output to prune
before it takes the writer lock. If contention prevents a supervisor from
recording a failed WordPress exec after it has proved its child stopped, it
can still remove that job's labelled containers. Reconciliation handles the
job record and its leases when the registry is available again.

A queued job runs from the release that admitted it, even when another
release's supervisor starts it on freeing a slot: the admitting release is
recorded beside its descriptor (`release.json`). Only a complete release
under `releases/` (its `.release.json` marker present) is used; otherwise the
job falls back to the launcher's own release. Cleanup keeps every release an
unfinished job names, so the fallback is for a release removed by hand.

Queued jobs never block. If the lock cannot be taken within 15 seconds the
install refuses with `remote_jobs_gate_unavailable`; an install that fails with
a status of 45 to 48 is reported as 1, so it is never mistaken for a gate
refusal. A row can stay `running` after its supervisor died: name each such job
with `--ignore-job JOB_ID` (repeatable), re-checked under the lock.

`sb job-list --active-only` can look busier than the gate: it also counts
`queued`, and a job that lives between two polls is never seen by the list
(the gate may still catch it). Trust the plan's `blockers`.

`--plan` reports `active_jobs` (`state` `observed` with `count` and up to 50
`jobs`, or `remote_jobs_gate_unavailable` when the listing could not be read)
and lists the ones the gate would refuse over under `blockers`; an unreadable listing is itself a blocker
(`{"code": "remote_jobs_gate_unavailable"}`). A confirmed migrate makes the
same read-only listing before it uploads anything, so it usually refuses before
the upload. The refusal, from either check, looks like this:

```json
{"ok": false, "name": "vps", "status": "degraded", "data": {},
 "error": {"code": "remote_jobs_active", "message": "1 server-side job(s) have not finished on the remote: <job id> (server-cli, running); ...",
           "jobs": [{"job_id": "<job id>", "kind": "server-cli", "lifecycle": "running"}],
           "job_count": 1}}
```

With `--json`, a failed `remote service migrate` (plan or confirm) exits 1.

Remote workspace list, status, migration planning, creation, reset, and destroy all
run the same read-only service preflight before sending a workspace request. The
selected owned MCP service must report `ownership=proven` and an admitted
compatibility verdict; an incompatible, unavailable, unknown, or unproven state
is refused without dispatching the workspace command. The refusal carries the
observed `compatibility` state and a remedy naming the remote, for example:

```sh
./sb remote service migrate my-remote --confirm --json
```

When a label matches more than one remote record, lifecycle control fails closed and
the JSON response includes the bounded candidate `workspace_ids`; retry with the
chosen opaque ID using `--workspace-id` rather than guessing from a path.

Confirmed migration also builds or repairs the staged Sandbox CLI and MCP virtual
environments and refreshes the revision-bound measured staging helper before stopping a
proven legacy process, so a runtime refresh cannot leave the replacement service without
its interpreter dependencies or image-stage authority.

The migration archive intentionally excludes local-only generated payloads such as
`node_modules`, Electron release/build output, `.cache`, and the existing runtime
directory. These artifacts are not imported by the remote Python CLI/MCP service;
excluding them keeps the supported upload within its bounded transfer window. Project
source deployment remains a separate operation.

## Shared Git history and opt-in Node package storage

New remote job workspaces copy their worktree and mutable Git metadata privately. Eligible
content-addressed files below `.git/objects` are hard-linked when the filesystem allows it.
Cross-device, unsupported, and permission failures fall back to a complete private copy.
Old-layout workspaces remain valid and reset through their legacy lifecycle until they have
a materialization receipt; Sandbox does not migrate or delete them automatically.

Generic Compose projects may explicitly opt in with `compose.nodeStore: true` in their
project-owned configuration. Sandbox never infers this from package files or scripts. The
generated overlay mounts exactly one Docker-managed volume named
`sandbox-nodestore-<canonical-family>` at `/sandbox-node` and exports:

```text
SANDBOX_NODE_STORE=/sandbox-node/store
SANDBOX_NODE_MODULES=/sandbox-node/node_modules/<canonical-runtime-id>
npm_config_store_dir=/sandbox-node/store
```

Each runtime gets a distinct dependency-tree child while the package store remains
family-shared. The project remains responsible for pointing its dependency tree at
`$SANDBOX_NODE_MODULES` and removing any project-owned per-workspace dependency mount. The
BuildKit package cache is unchanged. A consumer that ignores these variables keeps its legacy
behavior. `compose.nodeStore: false` restores byte-identical legacy overlay generation.

Use this reversible migration order for one reviewed family:

1. Record the source revision, current overlay, named volumes, used-space observations, and
   source `git status --porcelain`, `git diff --exit-code`, and `git fsck --full` results.
2. Stop only the selected family, update its project-owned dependency-tree setting, set
   `compose.nodeStore: true`, and inspect the generated Compose configuration.
3. Start two disposable sibling workspaces. Confirm the same exact family volume, the three
   paths above, successful installs, and no store/module content on the host bind.
4. Keep the old layout until the measured cutover is accepted. Roll back by stopping the
   family, setting `nodeStore` false, restoring the project-owned dependency mount/command,
   and starting it again before considering reclaim.

Named reclaim is separate and confirmation-gated:

```sh
./sb resources plan --node-store-family <canonical-family> --json
./sb resources cleanup --node-store-family <canonical-family> --plan-id <plan-id> --confirm --json
```

Apply rechecks running mounts and removes only the exact planned name. A missing volume is an
idempotent `already_absent` result. Never infer a family, use wildcards, automate this from
ensure/status/destroy, or use broad volume pruning. Package data is repopulatable by a later
install, not backed up or losslessly recoverable.

## 9. Troubleshooting a failed `host apply`

### `host_apply_lease_held`

New physical `.lease.lock` anchors and the lease directory are created with
owner-only permissions, independent of the caller's umask. The next lease operation on
a target (apply, destroy, exec) repairs legacy ones made before that rule: it drops
group/other write from the lease directory when it is a real directory the remote user
owns, and, while holding the anchor's flock, tightens a group-writable anchor to 0600 in
place: only the open inode itself, when it is the path's own (never a symlink target), a
regular file owned by the remote user with one link. It does this even while another
owner's lease body is present (a holder's open descriptor is unaffected), so a stale
holder can still be taken over. The inode is never replaced. Until repaired, such an
anchor refuses exact exec recovery and owner-panel WordPress sign-in (`owner share file
is not private`). Do not weaken recovery's permission checks or recreate the lock inode.

Every `sb host apply`, edge-only recovery, `sb host destroy` and `sb host stack down`
holds one lease per target on the remote,
`$SANDBOX_HOME/.sandbox/host-apply-<project>-<environment>.lease`, for the whole
operation, so two controllers cannot interleave changes to one target's route and
runtime. The lease file holds a random token, a random controller id
(`$SANDBOX_HOME/runtime/hosting/controller-id` on the controller) and the time it was
taken; nothing secret. For server-owner execution, the holder is instead the
first 32 hexadecimal characters of SHA-256 over `server-cli-exec:<job_id>` for
`sb host exec`, and over `server-cli:<job_id>` for a server-owner apply, edge
recovery, destroy or stack down (a nested apply uses its own job id). Such a job
appends the exact lease it wrote to its own job events
(`host_apply_lease_acquired`: holder, token, lease path, `project/environment`) and,
once a release is confirmed, `host_apply_lease_released`.

The lease never expires: an owner that outlived an expiry and kept writing would be
the interleaving the lease is there to stop. The controller that holds it releases it,
or takes it over on its next operation (an apply that crashed). When another controller
holds it, finish or re-run the operation from that controller. If that controller is
gone, first check on the remote that nothing of it still runs (no `sb` process for the
target), then remove the lease file there by hand.

Each server-owner job has a different holder, so a job never takes over a lease
merely because it runs as the same Linux user.

<a id="taking-over-an-ended-jobs-lease"></a>
A later server-owner apply, edge recovery, destroy or stack down takes over a lease
whose holder is a server-owner apply job of this server when, under the lease's own
lock, the lease file's holder and token match one `host_apply_lease_acquired` event of
that job for the same lease path and target, with no `host_apply_lease_released` for
that token; the job is terminal and not `interrupted`, recorded
`owned_work_stopped: true` with no stop error, took the lease between its start and
finish, and none of its recorded processes, its process group or any descendant job
still runs. If the host's boot ID changed since the job ran, none of its processes can
have survived, so an `interrupted` job or one without `owned_work_stopped` qualifies
too; every other condition still applies. That proves the job's own processes stopped, not a build or container
Docker or BuildKit may still be running for it; check `docker ps` and the build
before re-applying when that matters. The lease path is compared after normalizing
its spelling. The new holder's `host_apply_lease_acquired` is written before the lease
file, so a death between the two still leaves the record. The ended job gets a `host_apply_lease_taken_over` event naming the new job, and
the operation prints `took over the target lease of ended job <id>`. This also ends
the lease an apply keeps when its completion is withheld (effect unknown): it never
releases its lease itself. Taking the lease does not clear persisted host-state fences:
an `active_operation` or `recovery_uncertainty` record still refuses until
`sb host recover` settles it. A lease from a job that predates this record, from
another controller, or from a job whose end is not proven is never taken over.

One exec case is taken over as well: a later
server-owner `sb host exec` replaces a lease whose holder is the exec lease of a
top-level server-cli job with no child jobs in the server's own job registry when
that job is terminal, recorded `owned_work_stopped: true` with no stop error, ran
against the same target, took the lease while it ran, and none of its recorded
processes or its process group still runs (a changed boot ID also proves this). The supervisor records that proof when it
stops a job at its deadline, on a stall or on cancel, and when a job that ended by
itself (`succeeded` or `failed`) left nothing running
([remote-job-runtime.md](remote-job-runtime.md)). An `interrupted` job is never
taken over. The check and the replacement happen under the lease's own lock, so two
takers cannot both win, and `$SANDBOX_HOME/runtime/host-exec/audit.jsonl` gets a
`lease_takeover` line with both job ids. This ends the hand cleanup after an exec
whose command reached its own `--timeout`. It proves the job's own processes
stopped, not that a command Docker started inside the container has; Docker does not
signal it when its client is killed. Any other holder (an apply, a destroy, another
controller, or an exec job whose end is not proven) is never taken over and keeps
the behaviour below (an apply lease is covered by the rule above). `host retire-delivery` closes the delivery
record and its host-state claim; it does not release this separate lease.
Do not repeat retirement or replay an uncertain apply to clear it. Exact manual
recovery requires explicit operator approval after binding the lease holder to
the original job, confirming its terminal delivery and process cessation, and
checking a complete active-job inventory for competing writers. Hold the target's
existing physical lease lock, recheck the exact lease identity and content under
that lock, and remove only that lease. Preserve other leases, lock files and
uncertain operation evidence. A changed identity or incomplete cessation proof
refuses recovery; leases never expire automatically.

The on-host stack reaper (spec 077) does not take the lease; it only removes targets
whose lifetime record has expired. Controllers older than this lease do not take it
either, so update every controller that applies a private target.

### `binding_mismatch` after a remote's connection changed

Each deployment records a digest of how its remote was registered: SSH target, control
transport and URL, port and Sandbox home. Changing any of them, such as moving the control
connection to Tailscale, makes the next `host apply` refuse with `binding_mismatch`, even
though the machine is the same. The message then ends with
`(differs: registered_host_digest)`.

```bash
./sb remote rebind-host myvps --json            # report only
./sb remote rebind-host myvps --confirm --json  # record it
```

It refuses unless every hosted target on the remote records one host identity and one
machine, and the control service reached now proves that same machine. The confirmation is
tied to the exact registration it saw, so any later change refuses again until it is
confirmed again. Use the same Sandbox revision for the rebind and the following applies,
and run it while no apply is in progress.

### Observation-only receipt recovery

Do not retry ordinary `host apply` merely to learn whether a failed durable apply
already left its exact runtime ready. Apply may stage source before deciding replay
safety. Use the fenced recovery path:

```sh
./sb host status --project-dir DIR --environment ENV --remote NAME --json
./sb host recover --project-dir DIR --environment ENV --remote NAME \
  --job-id JOB_ID --original-request-id APPLY_REQUEST \
  --request-id RECOVERY_REQUEST --expected-generation N --json
```

Only a current-contract terminal `failed` job with a pre-effect hosting receipt can
reconcile. Generic and older jobs return `legacy_evidence`. Dirty or changed source,
target, manifest, deployed config, images, topology, one-shot receipts, partial
observation, torn epochs, stale generations, and mutation-requiring states refuse
before source, Compose, initializer, image, DNS, or Caddy effects. Exact success
changes only Sandbox-owned receipts and advances the generation once. Exact replay
returns `already_reconciled` without another observation or generation advance.
Recovery first writes an explicitly non-authorizing provisional marker, then immediately
re-observes under the same ownership. That marker advances no generation and exposes no
receipt, terminal success, or edge authority. A separate atomic commit promotes success only
when pre/post evidence identities match; a deterministic change returns `evidence_changed`
without any success window. A process-lost observation may resume only for the same
request/digest and persisted pre-effect phase. A process-lost provisional resumes only its
post-write observation. Different, malformed, or effect-entered ownership stays fenced.
The target identity covers the normalized registered SSH endpoint, control transport and
URL, Tailscale host, MCP port, remote name, and runtime home, but never the bearer token.
Endpoint configuration alone is not host authority. Current-contract recovery also binds
Feature 046's authenticated stable machine identity from apply to both sides of fresh
runtime observation. Missing, legacy, rebuilt, or repointed identity refuses. Recovery
uses an opaque domain-separated digest of the remote machine ID, not its hostname; the
raw machine ID is never returned or persisted in hosting state. Invalid or unavailable
machine ID makes the projection non-authorizing. Recovery
resolves registration only after target ownership and holds the shared registration guard
through durable commit; supported registration updates use that same guard. If apply
cannot measure Feature 046 identity, apply may continue but no recovery authority is kept.
Immutable image staging uses the same authenticated Feature 046 machine identity
even when the optional resource monitor reports partial evidence; capacity and
swap authority remain fail-closed until that monitor is complete. The measured
staging helper independently recreates the authenticated server projection from
`mcp/wp-server/server.py`: normalize `/etc/machine-id` with strip/lower, require
32 hexadecimal characters, then hash the `sandbox-host-machine-id-v1` domain
plus a NUL byte and the normalized ID, retaining 24 hexadecimal characters.
The standalone host-memory provider's hostname-based default is not this
server contract. Staging requires an exact policy match and independently fences
the raw machine epoch before and after staging. Raw identity is never returned.
Apply recomputes all registration-derived planning, canonical DNS records, origin checks,
and Cloudflare preconditions from the entry held under that guard. Recovery authority
stores a canonical non-secret desired edge intent plus digest; observation and immediate
pre-edge validation require an exact match, and the adapter uses the bound records. A
same-machine origin change refuses before DNS or Caddy effects.
Bound edge intent also supplies the exact certificate hostnames for proxied Origin CA
issuance. Limits are 64 routes, 128 DNS records, 64 unique certificate hostnames, 64 KiB
for edge intent, and 128 KiB for the complete operation. Overflow mints no recovery
authority.
Recovery has a command-owned predispatch path, so compatibility migration/finalization
and Compose/environment writers do not run before a recovery refusal.
Recovery requires explicit non-empty `--project-dir` and `--environment`; omission refuses
before manifest inference, remote lookup, target construction, or a writer. Its local and
remote Git head, branch, and clean-state probes run with a fixed synthetic environment and
`GIT_OPTIONAL_LOCKS=0`, without copying the caller environment. Every Git invocation overrides
repository `core.fsmonitor` and `core.untrackedCache` configuration. Status includes tracked
submodule worktrees, so neither configured executables nor a dirty committed submodule can
hide changed source.
JSON selector refusal is one bounded schema-1 envelope and a nonzero exit.

Eligible durable apply creates separate owner-only opaque secret-binding metadata.
Recovery reads only its metadata ID, key version, key identity, and non-secret secret-file
stat epoch; it
never calls the secret resolver or parses values. Missing, stale, environment-backed,
manually changed, or symbolic-link secret sources refuse before remote
observation. The source and binding key must remain safe owner-only regular files; source
epoch and key identity must remain exact.
The broker metadata root itself must be canonical and exact owner-only `0700`. Metadata is
read descriptor-relative without following links, bounded before JSON parsing, and must be
an owner-only regular `0600` single-link inode with the exact nested schema. Symlinks,
hardlinks, broad modes, wrong shapes, and oversized metadata refuse without exposing values.
Target ownership is acquired before the broker revision lock, which stays held from
metadata validation through durable receipt commit. The remote digest of secret-bearing
`environment.env` is HMAC-blinded locally before it enters persisted or public evidence.
The bounded broker guard also holds the canonical `.<name>.sb-secrets.lock` used by
generic personal-secret updates. Apply resolves and caches secret values, computes the
owner-keyed configuration identity, creates metadata, and durably accepts authority in
that one transaction. Every apply state write uses the file-and-parent-fsynced recovery
writer. The exact prospective operation, including an in-memory prepared key identity and
metadata reference, must fit before first key or metadata-directory publication. First key
publication and newly created authority-directory entries are parent
fsynced before hosts state can reference them. Legacy refusal occurs before target or
broker lock artifacts.
One-time login receipt updates also use that durable writer under their target/state lock.
The registration guard rejects symlinked or unsafe directories and symlinked, non-regular,
wrong-owner, broadly accessible, or multiply linked lock files.
Recovery lock/authority directories are exact owner-only `0700`; all existing parent
components are checked before creation, so a symlinked parent creates no child. A trusted
controller-owned `0755` runtime parent remains compatible, while `hosts.json` itself must be
an owner-only regular `0600` single-link file opened without following links.

Confirmed `--continue-edge` is a separate request referencing the successful
observation and evidence ID. It revalidates under the same lock and can call only the
declared Caddy/Cloudflare adapter. Missing governance, broader pending work, changed
evidence, or missing confirmation refuses. An uncertain edge effect creates a
target-level fence and cannot be repeated with another request.

Feature 047's immutable-image edge journal authorizes replay only inside its own
recorded image operation. Host recovery does not treat that journal, image state, or
retained edge readiness as governance approval. Until a canonical host-recovery
governance verifier exists, the public continuation command fails closed with
`governance_unavailable`.
Exact terminal edge replay returns the recorded `edge_only_completed` result with a replay
marker and never enters the adapter again; only observation replay uses `already_reconciled`.
Retained attempts and compacted tombstones are exact bounded schemas. Unknown/private fields
or impossible action, effect, result, and generation combinations invalidate the target before
replay; public replay is reconstructed from the validated safe fields only.
The complete timestamped prospective terminal is validated and reconstructed before commit
can mutate generation, receipts, provisional markers, uncertainty fences, or attempt history.
Active/provisional request IDs and digests must be disjoint from retained terminal identities.
Exact validated terminal replay is checked before live job lookup, so an expired job backend
cannot erase idempotence. Never-seen identities still require the job and create no state or
lock artifacts. One-shot initializer evidence is an exact bounded unique phase/state list
bound to the operation's expected initializer phases and topology; malformed, missing,
duplicate, or incomplete evidence cannot reconcile. Broker metadata opens nonblocking before
inode validation, so a FIFO or device path cannot stall recovery.
The durable operation independently binds the validated manifest's exact persistent and
initializer service partitions. Observed topology must equal their union, fresh service IDs
must equal the persistent partition, and completed one-shot IDs must equal the initializer
projection. Missing initializer projections or an empty persistent partition fails closed.

The reviewed Feature 047 implementation has no host-recovery governance projection.
The public command therefore returns `governance_unavailable` for edge continuation
in this revision. Its schema-v2 image planes are preserved as opaque sibling state and
never interpreted as recovery authority. The narrow adapter remains implemented and
locally tested for later activation; its presence does not make public continuation reachable.

Recovery evidence is not deployment or production proof. Production still needs the
exact terminal job, declared-service health, edge readiness, and direct public checks.

Long-running `host sync --watch` holds only its target effect lease after a short shared
state check. It does not hold the global hosting-state transaction for the watch duration,
so unrelated targets can continue. Login issuance stays under the bounded full lock.

**Read the error, not the exit code of a pipe.** `sb host apply` exits non-zero on
every failure, including a branch-gate refusal. Piping it to `tail`/`head` replaces
that status with the pager's, which reads as success — use `set -o pipefail`, check
`${PIPESTATUS[0]}`, or redirect to a file instead.

**Branch gates fire before any remote work.** `allowed_branches` (exact names, `"*"`
or shell globs such as `feat/*`) is enforced per environment, so a checkout on the wrong branch fails instantly with
`branch 'X' is not allowed for <environment>`. Deploy from the checkout whose branch
the environment allows.

**`insufficient remote disk for host apply`.** Before a confirmed apply, Sandbox
reads the remote filesystem metric through the authenticated diagnostics service
(or the registered SSH transport for older remotes). It requires the declared
`deploy.min_free_disk_mb` floor plus a 32 MiB rollback reserve. The reserve is
released after a successful apply and before DNS/Caddy rollback after a failed
Compose or health step, so a build that fills the disk does not immediately
remove the rollback path. Increase the manifest floor only after reviewing the
remote capacity; do not bypass the preflight with an ad-hoc SSH mutation.

**`failed to stat active key during commit: snapshot <id> does not exist`.**
BuildKit's snapshotter metadata is holding an active snapshot entry whose on-disk
directory is gone, so every cache-reusing build fails to stat it. `sb host apply`
now detects this and recovers on its own with a single `--no-cache` rebuild, which
regenerates the layer as a valid committed snapshot; later cached builds hit the
good one.

Diagnosing it by hand, if the automatic recovery is ever bypassed:

- The snapshot ids are **identical across runs**. Stable ids mean persisted
  metadata; a genuine in-flight race produces fresh random ids each run. This one
  comparison separates the two cases.
- `docker builder prune` does **not** clear it. The entry lives in
  `/var/lib/docker/buildkit/containerd-overlayfs/metadata_v2.db`, not `cache.db`.
- Ignore the accompanying `session healthcheck failed fatally: only one connection
  allowed` storm and `failed to read oom_kill event` warnings. Both are fallout from
  many build targets failing at once, not causes.
- Concurrency is not involved: a single-target build with no concurrency fails
  identically, and `COMPOSE_PARALLEL_LIMIT` does not serialize BuildKit's internal
  DAG.

Clearing the stale entry outright means stopping dockerd and wiping
`/var/lib/docker/buildkit`, which takes down every container on the host. The
`--no-cache` recovery is preferred precisely because it needs no downtime.

## 10. Known limitation / next step

**Live-verified against a fresh Ubuntu 24.04 VPS.** A real run against
`alim@212.47.72.49` installed Docker CE + compose, Caddy, the staged sandbox runtime, the
MCP venv, and the Playwright/Chromium tools venv. The remote now reports provisioned at
`https://sandbox-control.asb.bd`; Caddy owns public `80/443` by hostname, while the MCP
service itself binds only to `127.0.0.1:9174`. Bearer-auth probing reaches the app (auth
failures return `401`; the verified token now reaches MCP-level responses instead).
The HTTPS endpoint was then registered at its `/mcp` streamable-HTTP route and
successfully ran `fs_read`, `visit`, `wp_cli`, and `run_tests` against the VPS-side
`html-social-share-buttons` project. `specs/014-remote-vps-hosting/quickstart.md`
is satisfied for the public-HTTPS path.
### Runtime intent and remote instance recovery

The primary `sandbox.config.{json,yml,yaml}` file is deployed as a separate
runtime-intent layer even when it is gitignored or `deploy --source-ref` pins
an immutable commit. Machine-only `sandbox.config.override.*` files are never
transferred. Deploy and preview reconcile the resulting bind mounts before
activation, and activation refuses to create a symlink unless the selected
container can see the exact deploy target.

Remote instance inventory and teardown are explicit and name-scoped:

```bash
./sb instances --remote scaleway-sandbox --json
./sb instance delete <exact-instance-name> --remote scaleway-sandbox --yes
```

Use the inventory instead of guessing a runtime directory. Deletion targets
one validated instance name and lets the remote Sandbox CLI remove its own
runtime, volume, config block, and registry identity. Use the complete Compose
workspace name returned by `ensure`, including its suffix (up to 63 characters).
The 31-character limit still applies to WordPress names.

# Secure private image staging (Feature 050)

`sb host stage` is a confirmation-gated boundary between image trust and host
activation. It accepts one closed Feature 049 `VerifiedImagePlan`, an explicit
registered remote/project/environment, a replay-safe request ID, and an expected
stage generation. Machine-owned policy supplies the exact target, helper measurement,
credential binding, and GHCR repository-read recipient. Caller input cannot replace
those values.

The broker first takes one safe source snapshot: its opaque revision and the one-use lease
bytes come from that same snapshot, and consume never reopens the source. The transport then
opens the owner-only, mode-constrained helper directories, artifact, and manifest without
following symlinks. It hashes and executes the same already-open artifact inode through
`/proc/self/fd`, binding the closed artifact/entry/runtime/capability manifest. Existing
helper or manifest evidence is never overwritten when it disagrees. The configured
credential-source opaque revision must match before the helper launches. If a
plan-keyed staging bundle is retained after its short ready binding expires,
provisioning may rotate that one binding atomically for the same plan. Live,
revoked, malformed, or uncertain authority remains non-overwritable.
The staging callback crosses the broker boundary as a secret-free structured
value: bounded helper, pull, and observation failures remain their own public
stage codes. `broker_unavailable` therefore means lease preparation or source
resolution failed; it is not used to hide a failure returned by the remote
staging helper.
For a v2 `pull_failed` result, `host stage` and `--stage-status` include only
`pull_failure: {"image":"database|queue|web|worker","class":"denied|not_found|network|timeout|no_space|daemon"}`.
The helper uses bounded Docker output only to choose that class; raw stdout,
stderr, registry detail, and credentials are never placed in the result or ledger.
A v2 `observation_invalid` result also carries `observation_step`, one fixed name:
helper steps `anonymous_probe|daemon_start|inspect|repo_digest|platform|daemon_end|target_identity`,
or controller checks `controller_frame|controller_schema|controller_target|controller_image`.
An unknown step from the helper is dropped, never fatal.
The wrapper does not open `/`: `ProtectControlGroups=yes` can deny that operation in the
user manager. It instead opens the first absolute path component without following links.
Only that component may report systemd's mapped UID `65534`; the service home and every
descendant still require the exact service UID, with the protected helper namespace at its
exact owner-only modes.
Consume and invalidation share one lock. Invalidation can win first and wipe/refuse the
snapshot, or consume can win first and atomically detach that exact snapshot before delivery.
Once detached, later invalidation cannot replace or clear the delivered bytes. The detached
mutable copy is wiped after the callback on success and failure. Generic legacy broker leases
retain their separate consume-time source-read behavior and are never used for staging.

```sh
./sb host stage --project-dir /absolute/project --environment production \
  --remote production-host --verified-plan /absolute/verified-plan.json \
  --request-id release-2026-09-01 --expected-generation 0 --confirm --json
```

The command returns only a bounded `success`, `refused`, `failed`, `cancelled`, or
`uncertain` envelope. Success includes a canonical `StagedImageProof`; it does not
claim Compose, init, migration, service health, edge readiness, activation, adoption,
rollback, deployment, or production availability.

Per target, Feature 050 retains at most 64 full proofs, 4096 permanent request
tombstones, 64 live activation proof leases/pins, and 16 MiB of serialized authority.
At 4096 tombstones every new request ID returns `retention_full` before a helper or
credential effect. Replay of a compacted proof returns `proof_expired` and cannot
authorize activation.
One nonterminal request durably owns the target, including phase, effect boundary, unit,
cgroup, and cleanup evidence. Another request returns `target_busy`; uncertainty keeps the
owner as a fence. Admission reserves a full 1-MiB terminal proof frame plus its result
envelope inside the 16-MiB ledger before effects, so a terminal commit cannot discover
capacity only after pulling.
An exact replay of that owner returns `in_progress/accepted`, not `target_busy`. Read-only
`--stage-status` reports the same authority without opening a credential source or helper.
When the verified plan is no longer available, `host stage --stage-status
--request-id ID` without `--verified-plan` reads the local stage ledgers
(bounded to 64) for that exact ID and returns `request_found` with its digest,
phase, generation and result code, or `request_not_found` / `request_ambiguous`.
It is read-only and does not replace the plan-bound status for retry decisions.
For a confirmed v2 stage retry, the CLI also recognizes an already successful request
when policy provisioning has returned the ledger's advanced generation. It reconstructs
the original accepted generation from the retained proof and requires exact plan, policy,
target, request ID, and digest equality before returning that original result. It opens
no broker or worker on this path. Changed authority, uncertain work, and expired proofs
cannot use this generation correction. Do not generate a new request ID to evade a
retained conflict. Both normal submission and close-only reconciliation hold the shared
target mutation owner; refusal envelopes report the current ledger generation when known.
Private reconciliation may resume only a proven pre-effect owner after exact unit, cgroup,
workspace, and no-effect evidence. Effect-entered reconciliation is close-only: it can
release the fence only after read-only proof that the exact unit is inactive or absent,
the exact cgroup is empty or removed, and the staging workspace has no operation entries.
It never launches a duplicate helper.

For a v2 request already retained as terminal `uncertain`, use the separate protected
close-only intent with the exact original selectors and plan:

```sh
./sb host stage --project-dir /absolute/project --environment production \
  --remote production-host --verified-plan /absolute/verified-plan-set.json \
  --request-id exact-original-id --expected-generation 0 --reconcile --confirm --json
```

This does not replay staging. It reads no secret or broker source and starts no helper. It
only observes the derived deterministic user unit, exact cgroup, and fixed volatile
workspace. A pre-effect absent-unit, empty-cgroup, no-effect result is atomically closed as
`failed/precredential_bootstrap_failed`. An effect-entered request is atomically closed as
`failed/cleanup_reconciled` only when the unit is inactive or absent, the cgroup is empty or
removed, and the workspace is absent or empty. Every partial, active, ambiguous, present-
workspace, identity, plan, or policy mismatch leaves the old uncertainty and single-flight
fence unchanged. Exact replay returns the same terminal result; a different request ID may
retry only after the fully proven close releases ownership.

Success requires unchanged machine and daemon epochs, exact RepoDigest, signed
receipt config digest, platform, local image identity, and topology read from the digest-bound
`org.sandbox.application-topology.v1` image-config label. Failure or cancellation is safely
terminal only after the exact unit is inactive, its exact cgroup is empty or removed, and
the credential workspace is verified absent. Otherwise the result is uncertain and fenced.
On Docker 29's containerd image store, `docker image inspect` may expose the exact
RepoDigest as the local image ID; that representation is accepted only when the
RepoDigest is exact, while the signed receipt config digest remains independently bound.
The workspace parent is mechanically derived under `/run/user/<effective-uid>` tmpfs and
required to be owned by that user at mode `0700` before READY and therefore before
credential transfer. READY has a finite timeout that kills the whole exact owned user unit.
Launch identity, security properties, and user-slice cgroup are proven before credential
delivery. Normal completion accepts either the same loaded inactive unit or systemd's exact
not-found/inactive unloaded state, then requires the launch cgroup removed or empty.
Before READY, the only accepted output is `READY\n` or one closed ASCII failure frame of at
most 512 bytes with a fixed inode, plan, cgroup, or workspace phase/code. Unknown, partial,
or oversized output becomes `bootstrap_unavailable`; no credential is delivered. A fixed
credential-free helper self-check exercises the measured wrapper, exact transient user-unit
hardening, cgroup identity, and volatile workspace, then proves and clears its retained unit.
It has no broker, registry, Docker, plan, pull, or activation capability.

Cleanup observes a closed unit property set. An exact retained failed/dead attempt is reset
only after its PID and cgroup are absent, and completion requires a successful reset plus an
exact absent-unit recheck. A different Description, foreign cgroup, live PID, malformed
property set, or populated cgroup remains uncertain and is never killed, stopped, or reset.

### Immutable staged-image activation

Immutable delivery has four separate owners:

- Feature 049 verifies trust and creates an exact plan. It performs no pull or deploy.
- Feature 050 stages that exact image locally and owns proof custody. It does not activate.
- Feature 051 runs inspected init, exact no-build/no-pull replacement, health/edge proof,
  activation state, zero-init adoption, and one-generation local rollback.
- Feature 048 only observes interrupted Feature 051 runtime evidence.

The static command group is:

```text
./sb host image activate --project-dir DIR --environment ENV --remote NAME \
  --request-id ID --expected-generation N --verified-plan PLAN.json \
  --staged-proof PROOF.json --admission-deadline UTC-SECONDS-Z --confirm
./sb host image adopt --project-dir DIR --environment ENV --remote NAME \
  --request-id ID --expected-generation N --verified-plan PLAN.json \
  --staged-proof PROOF.json --admission-deadline UTC-SECONDS-Z --confirm
./sb host image rollback --project-dir DIR --environment ENV --remote NAME \
  --request-id ID --expected-generation N --verified-plan PLAN.json \
  --staged-proof PROOF.json --admission-deadline UTC-SECONDS-Z --confirm
./sb host image recover --project-dir DIR --environment ENV --remote NAME \
  --request-id ID --expected-generation N --activation-transaction sha256:... --confirm
```

The plan and proof paths are caller claims. Machine activation policy, exact authority
binding, rollback grant/subject, runtime capability, and edge policy are owner-only state;
the command cannot replace or widen them. Activation refuses aliases, tags, indexes,
builds, pulls, platform substitutions, missing/duplicate services, unsafe dependencies,
unexpected orphans, changed local identity, incomplete health, or uncertain edge delivery.
The machine bundle is accepted only as an owner-only, no-follow, single-link regular file.
Its rollback public key must match the binding and validate the grant's Ed25519 signature;
the signing key is never an activation input. The target-wide owner is acquired before the
registration guard and both remain held through the final host-state commit.
Admission deadlines use canonical UTC whole seconds ending in `Z`, for example
`2099-01-01T00:00:00Z`; offsets, fractional seconds, and timezone-free values refuse.

Compose replacement keeps the full private render inside the registered-host helper, passes
those bytes on stdin with the exact Compose project, and verifies post-up Compose config
hashes plus a fresh render. Each raw service config hash stays remote and crosses only as a
target-scoped HMAC that every fresh running, post-edge, and recovery observation must match.
Only a machine-keyed, target-scoped opaque HMAC over the complete raw render is
persisted. SSH returns a closed allowlisted projection; commands, entrypoints, arbitrary
labels/annotations, health checks, URLs, logging values, extensions, environment values, raw
private-render hashes, and inline content do not cross. The owner-only machine master stays
local. Only its machine/target-derived HMAC key travels in private stdin, is removed before
Docker runs, and never enters state, output, commands, or receipts. Redaction covers rendered
map keys as well as values.
Fresh running observation is also projected inside the helper. Complete `ps` labels, inspect
environment/arbitrary labels, and raw Compose hashes never cross SSH.
All top-level Compose configs/secrets and external networks refuse until a future contract
can snapshot their exact private bytes or immutable engine identity.
Public HTTP reachability does not identify a runtime
generation. Required-edge operations therefore stay `edge_incomplete` until an adapter
returns a durable receipt bound to the target, prospective generation, observation, route,
and application deployment identity.

`host image recover` never changes the existing failed-apply `host recover` contract. It
performs two read-only observations around a Feature 051-owned non-authorizing provisional
and never starts init/services, pulls/builds, or changes edge. Adoption requires a plan with
no init steps and performs no runtime or edge effect. Rollback uses only the one retained
previous local image, revalidates its complete local target/daemon identity and retained
rendered-Compose projection before replacement, records fresh running container identities,
and never obtains credentials or contacts a registry.

Local fake/unit acceptance does not prove a registered remote, live edge, rollback,
deployment, or production. Do not use these commands against a live target without the
separate authorization and validation gate for that environment.

Activation admission begins only after ordered custody has fully decoded and canonical-byte
compared the retained staged proof and matched its fixed ledger authority and exact record
revision. The stage lock stays held through policy admission and durable host acceptance.
Activation refuses before effects when proof custody is expired or ambiguous, or
when bounded terminal storage cannot be reserved. Recovery never accepts a caller digest or
partial container list as runtime proof. It requires every persisted selected service with
exact health, platform, local image, topology, and stable runtime identity, plus the exact
terminal edge receipt when edge is required. Init inspection is derived from actual runtime
inspect output and a fresh runtime epoch; expected values are not inspection evidence.

Machine activation policy now includes the exact Compose projection and edge route digest.
`edge_required` is authority, not a caller toggle. Terminal replay uses private retained proof
pin evidence to release exact custody without another runtime or edge observation. Image
defaults outside the declared init environment do not authorize init and do not cause a false
mismatch.

Image recovery represents a first activation with an explicit absent prior generation; that state
can classify only exact-new, never exact-prior. Recovery result slots are checked before the first
observation/provisional write, and every stored result has a closed versioned schema, SHA-256 request
binding, exact generation relation, and an `ok` value used identically by fresh and replayed CLI
responses. Edge observation derives its normalized route plan from the current validated manifest;
it never repeats a caller route claim as evidence. Adoption renders the authenticated machine-bound
Compose files and project while remaining read-only. Local, running, recovery, and init evidence use
fresh registered-target and Docker-daemon observations. Init platform architecture comes from an
independent image inspection, not an optional container-inspect default.

V2 replacement and observation both resolve a unique Compose profile when the default
render differs from the retained private render digest. Missing or ambiguous matches refuse before
replacement; the exact matching render feeds the no-build, no-pull Compose operation.

An exact activation terminal is looked up before current policy, grant, deadline, or custody
admission. It returns the immutable result and never recreates a released lease. Image recovery
atomically terminalizes the interrupted original activation as well as its separate recovery result;
exact-prior is a stable refused `recovery_no_effect` result and exits nonzero, while exact-new
promotion alone is successful. The retained terminal pin is closed and validates canonical lease,
holder, proof digest, and host-acceptance identities before it can release Feature 050 custody.
At generation zero with no current, previous, or active generation, terminal refusals and
non-promoted `recovery_no_effect` records bound to retained refusals do not establish a live
origin. Only this effect-free history may defer the pre-activation edge probe; active effects,
uncertain recovery, tombstones, and the post-effect probe still require live edge evidence.
Initializer values come only from the already rendered bound Compose service environment or a narrow
opaque provider. Values exist only in the synthetic child environment and private inspect comparison;
they are not placed in activation state, receipts, output, or command arguments. Running OS and
architecture come from an independent inspection of each container's exact local image ID.

Terminal replay uses the private retained pin before returning the public result. If the exact
accepted Feature 050 lease still exists after a crash, replay releases it; if it is already absent,
replay does not prepare or recreate it. Declared init values cross SSH only in a bounded private
stdin frame. The SSH command contains the public Docker argv and environment key names, never values;
remote output is value-redacted before capture. No value enters activation state or receipts. An
uncertain terminal envelope may coexist only with the same exact active request, transaction, digest,
and pin. That narrow pair remains fenced and exact replay returns uncertainty without new effects.

Raw `docker compose config` environment values and raw container `Config.Env` values never cross SSH
stdout. The fixed remote launcher strips Compose environments, selects only declared initializer keys
inside the remote process, compares inspected values there, and returns only key presence plus a match
boolean. After Docker creates an initializer, every later cache/image/runtime/target failure triggers
bounded stopped-container removal and private-cache erasure before refusal. The uncertain overlap also
requires `active.phase == uncertain` and byte-exact equality between `active.result` and the retained
public result; absent, distinct, or promotable variants are invalid state.

The private Compose selector is bound to the exact successful admitted render: Compose files, project,
closed image-override environment, and the machine-keyed, target-scoped opaque HMAC of the complete raw render.
Remote declared-value selection reruns with those exact inputs, refuses nonzero status or any stderr,
parses only bounded valid JSON, returns only a closed allowlisted projection, and requires the same
opaque identity before selecting declared keys. No arbitrary rendered value is returned or persisted.

Initializer names are target/image/declaration-bound and paired with an exact owner label.
Cleanup removes only that proven owner; a foreign or unproved name collision is never deleted.
Remote helper output redacts every observed rendered scalar independently, even when multiple
services reuse one environment key, and replaces longer overlapping values first.
Accepted transactions retain a closed recovery context with target, Compose project, and selected
services. Therefore accepted/preflight/init-pending/runtime-pending recovery remains reachable before
a candidate exists: exact prior, including an empty generation-zero runtime, closes as no-effect;
anything else stays unpromoted. Rollback also compares the retained prior Compose project before its
first runtime effect.

Image staging samples the authenticated machine projection at both observation boundaries. A projection change fails closed even when the private raw machine epoch and Docker daemon remain stable; raw machine identity is never emitted.

### Retained activation diagnostics

`host image status --project-dir DIR --environment ENV --remote NAME --json`
reads the local retained activation repository for the exact registered target.
It reports generation and the active request/transaction digest, phase and effect
flag under the shared owner. It needs no confirmation, plan, credential access
or remote runtime call. `state_unavailable` is not an empty state. The outer state
schema and active transaction schema are separate fields. This diagnostic does
not establish runtime health, release custody, or authorize a deployment retry.
Activation failures preserve fixed public result codes and may include an optional
`detail_code` from a closed diagnostic list. Private dependency error text is
never returned as a diagnostic.

### Opt-in stopped-container file secrets

`host image provision --provision-phase activation-bundle
--candidate-input-contract candidate-v2` selects the new private input contract.
The default remains `candidate-v1`; retained v1 candidates and recovery are unchanged.
Candidate-v2 requires the explicit execution graph. It cannot use legacy replacement.

The candidate still keeps captured source files owner-only. Its private Compose
render uses generated environment source references, while Sandbox prepares the
exact file bytes and declared UID/GID/mode in stopped containers through the
bounded Docker archive channel. It verifies those files before start and during
readiness. Files default to root/root and mode 0444, matching Compose. No source
secret becomes a container environment variable. Read-only root filesystems,
mounted `/run` or `/run/secrets` paths, symlinks, and conflicting private files
refuse; Sandbox never weakens those settings or writes through such mounts.

Initializer copying occurs only after the exact created container identity has
been saved. A partial copy or lost acknowledgement remains fenced by the graph;
replay does not recopy or restart it. A new contract has a different preparation
identity and configuration HMAC. Explicit v1-to-v2 provisioning may replace only
expired old admission authority, with no active owner; the old document remains
archived. Selecting v2 does not settle an uncertain activation or authorize data
reset, rollback, or deployment. Release and production use require review of this
security-control change plus Linux and installed-controller acceptance.

### Deployment preparation and operator handoff

`host image authority --project-dir ... --environment ... --remote ... --json`
returns only configured authority identity, revision and public-key digest.
`host image provision --provision-phase machine-policy --use-installed-authority`
reuses that exact target-installed authority. It conflicts with explicit rollback
key/authority/provider fields and never chooses or generates another key.
Without `--confirm`, machine-policy provisioning is a read-only plan: it checks
the receipt and target and returns `planned` with the receipt and policy digests,
target paths, and whether the policy and authority are already installed. It takes
no target lock, does not open the rollback signer, and writes nothing. The
stage-bundle and activation-bundle phases still require `--confirm`.
Activation-bundle provisioning now returns snapshot and grant expiry timestamps.
A refused provision also reports `phase` and, when known, a value-free `detail`:
the failing step (`activation_bundle.read`, `.validate` or `.compare`) plus the
exception class, or `unlisted_code:<code>` / `unclassified:<class>` where the code
was collapsed to `artifact_invalid`. It never carries messages, paths or values.

`host image forward-review` takes the exact plan, staged proof, request ID and
expected generation. It returns `not_required`, a native `approval_required`
subject, or an installed cryptographically verified matching approval. It never
signs. The deployment frontend can pause between a successful durable preparation
job and an independently reserved activation job without generic job retry.

Incident `host image settle` adds `containment-plan` and `containment-apply`.
The confirmed apply binds the exact transaction, generation and container
identities, disables their restart policies and stops them. Its plan retains the
original restart policy; volumes, images and containers are not deleted. It does
not kill unrelated host processes or claim settlement quiescence. A partial apply
requires retained-request inspection, not a second identity.
Read-only containment refusals distinguish paused/restarting containers, invalid
container state, and missing process ownership through fixed codes. They expose
no process command lines, inspected environment, or private binding material.

`sign-approval` and `sign-forward-approval` are separate protected settlement
phases. Both require `--confirm` and the exact reviewed inputs. They use the
already installed public authority and SSH agent, sign distinct fixed namespaces,
verify the signature, then install it in the existing approval store. The forward
phase also takes `--forward-review` and `--settlement-data-assessment`. Neither
phase is invoked automatically by deployment. These consequential authority
changes require human review before release.

Database and artifact preservation use the bounded [hosted data recovery](hosted-data-recovery.md)
operations. Public interface additions require source gates and a supported remote
service migration; verify the `compatibility` verdict in `remote service status`
before use (exact revision equality under `--strict-runtime`).

`host image status --request-id ID` returns the exact retained terminal result,
active status, unknown status, or retained-without-result marker through the
activation owner. It never re-enters activation. A frontend can recover a lost
committed reply even after its original admission deadline expires.

### Opt-in shared local-image bundle (pack 9)

`sb host image build-local --receipt-version v2` saves all built image references
in one raw `bundle-1.tar`. The default remains v1 (one archive per image).
V2 retains per-image `artifacts` identities and service keys, and moves transport
hash, byte size and exact sorted image membership into a closed `bundles` map.
Local and remote schema namespaces end in `.v2`; canonical digests bind the full
receipt. Portable config IDs remain the only accepted destination IDs.

Push transfers the entire bundle once when any reference differs, then verifies
all references before publication. All-present receivers upload zero bytes.
`loaded`/`skipped` describe images at the initial locked observation; skipped
images can still travel inside the bundle. `transferred_bundles` and
`transferred_bytes` report transport separately. `--artifact-timeout` applies to
the whole bundle; size the aggregate `--timeout` accordingly. Staging, import and unpacking
reserve at least three times the bundle bytes, with a default 1 GiB storage floor.

Older clients reject the v2 schema before transfer writes. Roll back by using
the older client with a separately exported v1 receipt; there is no automatic
fallback or conversion of persisted receipts. Do not overwrite retained v1
output directories when selecting v2. No remote acceptance is implied by local
proof. Protocol 14 introduced this contract; the reservation lifecycle below requires protocol 17.

### Shared-bundle runtime upgrade and review fixes

V2 export requires **Docker >=25 with the containerd image store** on the
builder. Classic graphdriver stores and legacy saves must use v1. The builder
check runs before builds or export writes; a classic `repositories` archive
also receives an explicit unsupported-builder error. Archive member validation
runs only on the client. It remains a separate read from the hash/stream pass
and therefore relies on the controller owner's runtime-directory trust.

V2 storage admission always runs. An unset or zero `storage_floor_gb` uses a
1 GiB floor; a configured positive floor is retained. The reservation is at
least **3 times the full bundle bytes**, including on partial receivers, for
staging, import and unpacking. The load timeout is 1800 seconds plus one second
per started MiB. Controller aggregate/per-artifact deadlines may expire first;
the worker continues under its fence. V1 keeps its existing storage policy and
1800-second load limit.

Before v2 load starts, the worker persists `load-unverified` and changes
`load-fence.lock` to mode 0400. Successful Docker completion restores mode 0600
and removes the marker. A load timeout, CLI error or worker death leaves the
engine quarantined: new controllers refuse the marker, and old controllers
refuse the unsafe fence mode. The result is unknown, never permission to start
another import. There is no automatic quarantine reset. An operator must first
independently establish that the daemon is idle, for example through an approved
Docker maintenance stop, before restoring the owner-only fence to mode 0600
and removing `load-unverified`. Do not clear it merely because a CLI exited.

Protocol 14 introduced the v2 receipt/transport shapes and also recorded existing
`cmd_retention` shape drift: `commands`, `remedy`, and `skipped`. These retention
keys were missing from the pinned protocol-13 manifest; pack 9 did not add that
retention behavior. The first review fixes advanced the protocol to 15; the reservation lifecycle
follow-up below requires **17**, as required by the shape gate. From the upgraded
checkout, **migrate each runtime before changing client pins**, including for
v1-only verdict-gated commands.
A protocol-13/14/15/16 runtime cannot serve this protocol-17 client.
No v1-only compatibility exception is added to the global verdict gate.

From the upgraded Sandbox checkout, review and explicitly authorize the migration:

```sh
./sb remote service migrate NAME --plan --json
./sb remote service migrate NAME --confirm --json
./sb remote service status NAME --json
```

Check the installed revision and compatibility range in the status response
before using verdict-gated commands. These are operator rollout instructions;
this change performs no remote migration. Old clients remain within the runtime's
served range, but their v1 archive behavior does not gain v2 support.

In v2 results, `skipped` means initially verified at the locked observation.
Those images still travel inside a transferred full bundle and may be re-imported;
`transferred_bytes` and `transferred_bundles` expose the transport cost.

Legacy workers can leave private `.upload-*.tar` files after a hard kill;
those names still require operator reconciliation. Protocol 31 v2 pushes use
independent 8 MiB chunks instead of a single contiguous prefix. Re-run the same
sealed-receipt push: verified chunks can be present in any order, corrupt chunks
are invalidated individually and only missing chunks are sent. The full bundle
hash is recomputed from ordered chunks before Docker; no second assembled tar
is written. See [chunk resume and connection costs](../README.md#resuming-an-interrupted-v2-upload).

`--upload-streams N` (1–8) defaults to8 for v2; explicit 1 is the serial fallback.
The pool is bounded, stops scheduling on failure and performs no automatic
chunk retries. SSH authentication is serial and paced, with at most three
transient setup attempts (1 s, 2 s backoff); established masters are reused. Progress gives stream count, chunks done and aggregate
decimalMB/s; JSON upload statistics distinguish retained and uploaded bytes.
The logical `transferred_bytes` compatibility field remains full-bundle bytes.
No implicit switch to a legacy upload or registry mode occurs.

One exclusive worker flock spans coordinator and receivers: same-UID private
Unix IPC duplicates its open file description via SCM_RIGHTS. Closing/killing
the coordinator leaves receivers holding the same fence. Receivers do not
release reservations or unlock that description. Duplicate chunk writers refuse
under per-chunk locks; finalization waits for every receiver to settle. A new
receiver waits up to 30 seconds for a stream slot while the previous one
finishes; only an expired wait refuses it. The
outer target-engine lease, storage reservation, mode 0400 fence and durable
quarantine remain. Unknown loads require operator reconciliation, never a force
retry. Successful load removes its chunks. Idle failed retention is at most
2 GiB/four plans; unrelated chunks and orphan image reservations are reclaimed
before any later v1/v2 storage admission, under the exclusive fence with no
quarantine or active worker. A reclaimed plan keeps its manifest until its
project's reservation is released, so an interrupted reclaim is finished by the
next one. Stale >24h plans also expire there. The full 3x
budget remains conservative on retries.

The fixed workers use Linux Unix sockets and SCM_RIGHTS; an unavailable or old
chunk handshake refuses rather than bypassing the fence. At eight data streams,
up to ten SSH connections (engine lease, coordinator and eight receivers) can
coexist. MaxStartups/authentication contention, sshd/Python memory, crypto CPU,
file descriptors and buffers are shared-host rollout concerns. The implementation
changes no sshd setting and offers explicit serial fallback. No real-host
throughput or memory headroom is guaranteed by fake tests.

Runtime adoption/re-pin requires separate owner approval; nothing is installed
by this source change. Pre-transfer identity revision refusal remains
`remote_runtime_revision_mismatch`, with safe revision values and a status command.

### V2 reservation lifecycle and quarantine recovery

V2 holds the engine lease before reconciling reservations and admitting the full
3x bundle budget. Reconciliation also acquires the worker fence and checks there
is no quarantine marker. Only then are `kind=host-local-images` reservations for
the exact target provably orphaned and automatically removed. Other targets and
ordinary job reservations are preserved. A delayed worker must verify its token
still exists before acknowledging readiness; a reaped token cannot import.

The controller sends no archive bytes before the exact readiness acknowledgement.
Readiness is read only from stdout. SSH stderr warnings are kept as bounded
diagnostics; unexpected stdout still refuses before any archive bytes are sent.
Local preflight failures, SSH failures without acknowledgement and early worker
exits release the operation's reservation. An acknowledged worker killed during
upload is reconciled when its fence is free and no marker exists, either during
failure handling or before the next admission. Live workers and quarantine are
never reaped. Cleanup failure cannot hide an original error or replace successful
publication; successful v2 JSON reports `reservation_cleanup_pending` if necessary.

V2 operation reservations use a numeric year-9999 expiry so older admission and
reclaim readers retain them too. Confirmed Docker success durably releases the
operation before clearing quarantine and acknowledging completion. A timeout or
uncertain import retains both reservation and quarantine until reconciliation.
Ordinary job/deploy reservations retain their 45-minute policy. Safe same-owner
0644 ledgers written by old clients are accepted and tightened to 0600; group or
other write access, links and foreign ownership refuse. Release waits up to ten
seconds for the ledger lock. A tight all-present v2 host can still fail the full
budget check; select a separately exported v1 receipt for that fallback.

The reservation lifecycle was introduced in protocol17; this checkout requires **protocol 24**. Migrate runtimes first using the
plan/confirmed migration/status workflow above, then bump client pins. No remote
migration is performed by this change.

After independently proving daemon idleness, for example through an **approved
Docker maintenance stop**, run this self-contained command **on the target as the
Sandbox owner**. It uses Python's standard library only; no Sandbox checkout,
package import or PYTHONPATH is required. Set the registered Sandbox home if it
is different from `$HOME/sandbox`. The command takes both engine and worker locks,
releases the marker's exact reservation, restores mode 0600 and removes the marker.
It also handles legacy plain-text markers. It refuses while a worker holds the
fence. Do not run it just because a CLI timed out.

```sh
SANDBOX_HOME="${SANDBOX_HOME:-$HOME/sandbox}" python3 - <<'PY'
def release_storage_reservation(store: str, reservation_id: "str | None", *,
                                orphan_target: "str | None" = None, verify_only: bool = False,
                                lock_timeout: float = 10) -> None:
    """Atomically release only one owned operation reservation; usable in workers."""
    import fcntl
    import json
    import os
    import re
    import stat
    import tempfile
    import time
    from pathlib import Path

    if reservation_id is None and orphan_target is None:
        raise ValueError("operation or target required")
    if reservation_id is not None and not re.fullmatch(r"[0-9a-f]{32}", reservation_id):
        raise ValueError("invalid operation reservation")
    root = Path(store)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("unsafe reservation store")
    lock = os.open(root / "reservations.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("unsafe reservation lock")
        deadline = time.monotonic() + lock_timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("reservation lock busy")
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        try:
            fd = os.open(root / "reservations.json", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if verify_only:
                raise ValueError("operation reservation missing")
            return
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > 8 * 1024**2):
                raise ValueError("unsafe reservation ledger")
            # Older admissions rewrite this same-owner ledger as 0644.
            os.fchmod(handle.fileno(), 0o600)
            entries = json.loads(handle.read(8 * 1024**2 + 1))
        if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
            raise ValueError("invalid reservation ledger")
        if verify_only:
            if not any(e.get("id") == reservation_id and e.get("kind") == "host-local-images" for e in entries):
                raise ValueError("operation reservation missing")
            return
        retained = [e for e in entries if not (
            e.get("kind") == "host-local-images" and e.get("target") == orphan_target
            if orphan_target is not None else e.get("id") == reservation_id)]
        if retained == entries:
            return  # Idempotent after an acknowledgement was lost.
        if reservation_id is not None and any(e.get("id") == reservation_id and e.get("kind") != "host-local-images" for e in entries):
            raise ValueError("reservation ownership differs")
        descriptor, temporary = tempfile.mkstemp(prefix=".reservation-release-", dir=root)
        try:
            with os.fdopen(descriptor, "w") as handle:
                json.dump(retained, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, root / "reservations.json")
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    finally:
        os.close(lock)

import fcntl, json, os
from pathlib import Path

home = Path(os.environ["SANDBOX_HOME"])
root = home / "runtime" / "host-local-images"
marker = root / "load-unverified"
fence = root / "load-fence.lock"
with (root / "engine.lock").open("r+b") as engine, fence.open("rb") as worker:
    fcntl.flock(engine, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    raw = marker.read_bytes()
    reservation_id = None if raw == b"load outcome unverified\n" else json.loads(raw)["reservation_id"]
    if reservation_id is not None:
        release_storage_reservation(str(home / "runtime" / "storage"), reservation_id)
    os.fchmod(worker.fileno(), 0o600)
    os.fsync(worker.fileno())
    marker.unlink()
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
PY
```

Markers from genuine uncertain imports still require manual idle verification.
Unmarked orphan reservations self-heal on the next v2 attempt under the lease,
fence and marker checks. Never delete or reset the complete reservation ledger.
A hard-killed worker can retain an owned `.upload-*.tar`; inspect and remove only
that owned staging file after proving idleness. No automatic staging sweeper is added.

### Local-image remote command failures

`local_images_remote_failed` includes the nonzero SSH/remote exit status and a
bounded, redacted stderr diagnostic. Stdout is never used as an error fallback.
The helper bounds input to a complete-line tail within 16 KiB before decoding,
then redacts SSH identities, ports and absolute remote paths before the final
350-character display limit. It performs no extra remote lookup. Commands and
stdin are not echoed. Read the final
exception line before retrying; a failure during v2 reservation reconciliation
happens before storage admission and bundle upload.

For example, `ValueError: unsafe reservation ledger` can mean that a legacy
controller wrote `runtime/storage/reservations.json` as 0664 under umask 0002.
The v2 reconciler intentionally refuses group-writable ledgers. New admissions
write mode 0600, and old non-writable 0644 ledgers are accepted and tightened.
Do not weaken that validation, reset the ledger, or remove reservations.

With the owner's approval and deployment holds claimed, verify that the storage
directory is private (0700), the lock is private (0600), and both the directory
and the single-link regular ledger belong to the remote operator. While holding
`reservations.lock`, tighten only the legacy ledger mode to 0600; preserve its
contents. This permission correction is reversible and does not clear live
reservations. Retire the old writer from active use: running it again can recreate
the group-writable file. Then retry the same immutable receipt.


### Managed loopback port conflict recovery

`host plan` reports `runtime.port_observation: provisional`: its local port is
not an availability claim. Every apply obtains a complete bounded listener,
Docker publication and host-summary observation through the selected owner or
legacy runner before summary/source/target effects. Missing or ambiguous facts
refuse. Valid exact primary publications retain their port, including saved
aliases proven by retained physical machine evidence. Unknown owners reserve ports.
Interface-qualified addresses are normalized while reserving the same TCP number.
The Docker scan lists running containers twice and takes publications from every
container in either list, reading each list's containers in one batched
`docker inspect`. Only the applied target's own Compose project is scanned
strictly: one of its containers removed outright (Docker's own "no such object"
reply for that id) restarts the scan from a fresh list, and own churn that does not
settle within eight scans refuses. Every other container (other targets, CI jobs,
test stacks) only claims ports: one removed mid-scan is dropped, never retried, so
container churn elsewhere on the host cannot fail an apply. A container that
leaves the list but still exists (a restart loop) keeps its host ports only as an
unknown-owner reservation without container addresses, so its stale facts can
refuse a port but never prove socket ownership. Two containers claiming one TCP
number make only that number unusable. Any other Docker failure still refuses.

A refused probe prints one fixed line, `sandbox-port-probe: <stage>/<kind>` (for
example `own_containers/unsettled`, `socket_probe/exit`, or `port_check/TCP port
20001 has an unknown listener`), and the apply error carries it as
`hosting_port_observation_failed: host port probe failed (<stage>/<kind>; other
output withheld)`. Only a line of exactly that shape is relayed; Docker output,
paths and exception text never are. The exec-target snapshot restarts its project's list/inspect/re-list the
same way whenever a container vanishes or the re-list differs.
For IPv6, both `[address%interface]` and the `[address]%interface` form emitted
by `ss` are accepted. Unmatched brackets and duplicate scopes still refuse.
An existing loopback socket is exempt only when a privileged read-only probe
ties its kernel inode and held process descriptor to a root-owned `docker-proxy`
executable and its exact published container destination. Matching Docker labels
and ports alone are insufficient. Unknown or unsupported socket owners refuse
reuse of that port; Docker NAT without a host socket remains supported.
Reservations proven to belong to another physical machine do not occupy this
host's namespace; records without that proof remain conservative reservations.
For a legacy target without a summary, the exact primary-only generated
`compose.override.yml` format conservatively reserves its port. This bounded read
requires a regular, single-link, owner-owned file and rejects symlinks, extra
content and unsupported overrides. It grants no ownership or reassignment
authority. Malformed existing summaries always refuse allocation. A missing
summary without a supported legacy override also refuses allocation; ordinary
housekeeping files are not target directories. This does not change named-stack
port probing.

If a follow reports a reserved port without matching saved or live evidence,
run `sb host status --remote REMOTE --name NAME --json` and check
`apply_reservation`, the generation and both revisions. Generation zero
with no confirmed revision can mean an interrupted first apply. Inspect the
original job and check for active users. Follow the read-only
`apply_reservation.next_command`. For a named stack, find its slug in
`host stack list --json` and check `uses` and `last_apply`. A later attempt
may have replaced the original job. Only run `host diagnose` from a
controller that holds the recorded manifest.
If the exact runtime is ready and the failed job has its original receipt,
use [observation-only receipt recovery](#observation-only-receipt-recovery)
to reconcile it in place. If a different process holds the old port, check
the explicit reassignment requirements below. A reservation alone cannot
prove ownership. Without either proof, keep the reservation. Recreating
a disposable stack can lose data and needs the owner's approval.

The local owner and endpoint clients use a compressed, hex-encoded reply
inside the bounded process channel. This keeps the exact record needed
for rollback. Direct SSH still compresses long replies.
If a reply cannot be decoded, the diagnostic gives the operation, exit
status, byte counts and any truncation. It omits both output streams.

A failed partial apply can explicitly replace its conflicting managed port:

For an existing rendered stack, a Tailnet owner CLI may start in a staged
controller checkout. Its `host apply` submits a nested job bound to the retained
application worktree while the original parent is live. The reply reports child
acceptance and its job ID, not delivery success. The child retains the complete
port-recovery tuple, image receipt, explicit effect options and lock-wait policy;
all ordinary source, generation, failed-attempt and port checks still run there.
Canonical empty-overlay fingerprints count as clean without changing their
stored bytes or replay identities. A real overlay or a mismatched source still
refuses admission. No existing stack is re-rendered or removed by this handoff.

```text
sb host apply --remote REMOTE --project-dir PROJECT --environment ENV --confirm \
  --reallocate-loopback-port OLD --expected-generation N \
  --original-request-id FAILED_CHILD_REQUEST
```

This opt-in is apply-only. It requires the exact retained failed child job,
terminal non-delivered operation, target, physical machine and unchanged hosting
generation. If the previous delivery is still nonterminal, inspect it and use
supported `host retire-delivery` only when eligible. This flag never retires it.
The old number must also match a same-target summary bound to that failed request;
the argument alone cannot establish an allocation, even if local state never
saved one. A free old port, live target primary publication, active operation,
successful delivery, missing evidence or stale fence refuses. Reapply uses a new
durable request identity; preserve the original child request as provenance.
Any live publication by the predecessor on its old port refuses reassignment,
even when the successor changes its service name or internal container port.

The selected new port, old binding, failed operation/job and summary digests are
bound into configuration and admission receipts, with predecessor history retained.
A retained replay uses that chosen number. It never selects another port after
admission. Named volumes, Compose project and target/copy identity are preserved;
normal full-recreate/initializer behavior still applies to a partial failed target.

Builds run outside ingress locks. Immediately before the same Compose up, a fresh
check of the admitted primary/gate pair runs, and the check plus the up hold the
server's compose-publish lock (`/run/lock/sandbox-hosting-compose-publish.lock`) so
no other target's up binds the pair in between. It is not an edge lock: route
installs, certificate reloads and Caddy transactions never wait on a recreate. One
up waits for another for its build budget less 120 s (at least 30 s, at most 300 s,
added to the up's own timeout); a lock still held then exits 75 before anything runs,
the apply refuses `hosting_compose_publish_busy` with exit status 75, and a follow
retries on its next poll. A blue-green base up that meets a busy lock after the route
moved to the new side is an ordinary failed recreate instead (the runtime changed).
Host storage reclaim treats a held compose-publish lock as an apply in progress. Root-owned locks use the supported noninteractive sudo wrapper;
the check and Compose run as the observed account. A fixed context allowlist,
original groups, working directory and umask cross the privilege boundary only
through anonymous stdin. Provider/application environments are not copied.
The fresh recheck must match the originally observed Docker daemon ID before up.
Missing sudo authority or account/context restoration refuses,
with no unlocked fallback. Route transactions remain outside this critical section.
Noncooperating processes can still race Docker/kernel binding and cause a failure.

Controller and installed owner must carry this source revision before this option
is used. The installed CLI parser is the wire grammar; no new envelope or schema
version is introduced. Deployment must verify the installed revision independently.
Source review is required before deployment; tests and runtime acceptance were
not performed as part of this source-only implementation.

### Resumable upload safety and failures (pending runtime migration)

V2 uploads keep the default eight streams (one is the serial fallback), but
authenticate upload-owned SSH masters serially, at least 250 ms apart. Each
master carries many sequential chunk channels. Channel fallback to a fresh TCP
connection is disabled; transient setup refusals get at most three attempts with
1 s and 2 s backoff. Authentication denial is never retried. At most **one**
connection from this upload can be unauthenticated at once; two already
authenticated lease/coordinator connections plus eight masters give ten
established connections. Other controllers still share the host's limits.
The masters exit on normal completion, or after 60 idle seconds following a
controller crash. No payload retry is automatic.

Successful Docker loads remove their chunks before releasing the reservation.
Idle failed caches retain at most 2 GiB across four plans; a crash may leave a
larger, fully reserved active bundle until fenced reconciliation. Every v1/v2
push reclaims unrelated idle chunks under the engine lease and exclusive worker
fence **before** storage admission. Active receivers and quarantined/uncertain
loads cannot be reclaimed; their safe refusal takes priority over deployment.
The floor and full 3x admission estimate remain unchanged.

Manifests are private temporary files, fsynced and atomically renamed; an invalid
manifest, including JSON that exceeds parser recursion depth, can be rebuilt
from the incoming digest-bound manifest immediately.
Worker refusals carry a stable cause, phase, safe actual values and known effects
through text and JSON, plus an inspection/repair instruction, an exact same-receipt
resume command and no bypass for shared-host integrity. An uncertain load never
claims nothing changed. Inspect quarantine before replay.

Each established SSH connection costs server sshd processes, encryption and
kernel buffers plus a Python receiver when active; no per-connection memory
budget is claimed. Saved read-only host evidence reports MaxStartups 10:30:100,
MaxSessions 10 per TCP connection, LoginGraceTime 120 s and MaxAuthTries 6.
The serial authentication budget stays below ten; unrelated logins can still
reach the shared threshold. No host configuration was changed.

### Layer-delta v2 transfer and remote blob cache (protocol 34)

For `sandbox.host.local-images.v2` bundles (`bundle-1.tar`), `push-local` inspects
the local tar layout (`blobs/sha256/*` spans `>= 64 KiB` plus exact tar framing)
and probes `$SANDBOX_HOME/runtime/host-local-images/blobs/sha256/` under
read-only permissions checks before uploading:

- **Cold cache / first push:** Uploads full tar bytes through `schema: 2` sparse
  chunks, verifies end-to-end SHA-256 against the receipt before `docker image
  load`, atomically stages new blobs (`0o600`) under `blobs/staging/` after
  Docker exits `0`, and promotes/pins them into `blobs/sha256/` and
  `blobs/targets/` only after remote receipt publication succeeds.
- **Warm cache / repeat pushes:** Streams only tar headers, metadata, and blobs
  missing from the remote cache over the same parallel chunk transport. The
  remote coordinator reassembles and verifies every cached blob's SHA-256 and
  the full reconstructed archive SHA-256 (`bundle_digest`) before quarantine and
  `docker image load`.
- **Retention & reclamation:** Keeps blobs referenced by the newest two
  published receipts per `(project, environment)` target, enforces a 14-day TTL
  and a 4 GiB cap (newly pinned blobs for a single oversized receipt remain
  pinned until superseded/reclaimed on subsequent reconciles or pushes), and
  reclaims unreferenced/expired blobs during fenced reconciliation before storage
  admission.
- **Explicit fallbacks & closed security:** Permission/symlink/hardlink/`0000`
  (`EACCES`) defects in `blobs/` refuse closed
  (`local_images_unsafe_blob_cache`; if discovered post-load, quarantine is
  preserved for inspection and remediation). Pre-load cached blob or reassembly
  mismatches (`load == "not_started"`), un-analyzable local archives, oversized
  delta manifests, probe timeouts or non-security probe failures
  (`blob_probe_timeout`, `blob_probe_unavailable`), or older unsupported
  runtimes at the transport layer fall back once to a full `schema: 1` chunk
  upload (note CLI readiness gates enforce `CONTROL_PROTOCOL_SPOKEN >= 34`
  before invoking the transport unless migrated, while older `<= 33`
  controllers continue working with protocol-34 hosts via `schema: 1`) and
  report `upload.transfer_mode = "full_fallback"` with `upload.fallback_reason`
  plus `cached_bytes`, `delta_saved_bytes`, and `uploaded_bytes` in `--json`
  output.
