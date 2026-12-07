# Managed installation: ported authority and deferred cutover

Source: `origin/plan/shared-server-installation` at `27bcd84e3` and the
uncommitted working tree on top of it (snapshot:
`/Users/alim/Sites/git/.scratch/sandbox/wip-snapshots-20261207/stack1-installation/`).
That branch numbered this work Spec 089. On this line `specs/089-*` is the stack
branch follower, so nothing here touches `specs/` or `.specify/`.

## Stage 1: ported (this branch)

`sandbox/installation/` holds read-only authority checks. No CLI command, MCP
route, uninstall guard or job-supervisor hook uses it yet, so behaviour of every
existing command is unchanged.

| Module | Role |
| --- | --- |
| `paths.py` | Fixed managed paths (`/var/lib/sandbox`, `/etc/sandbox`, `/usr/local/lib/sandbox/releases`, ...) and personal home selection without the core facade. |
| `binding.py` | Durable identity under `runtime/installation/`, explicit `initialize_installation(confirm=True)`, and the service-bound binding. A full binding needs the live `SANDBOX_REMOTE_MCP_MARKER`; a missing marker never falls back to disk. A managed layout additionally needs a root registration in `/etc/sandbox/installation.json` whose identity, marker, revision and policy digest match. |
| `root_store.py` | `RootDirectory`: descriptor-relative reads and writes under root-owned, protected ancestors, with inode identity re-checked after every use; root-only writes; lock anchors. |
| `extensions.py` | Capability registry (empty by default) and fixed root extension metadata (`hosting.baseline.worker.v1`, `hosting.baseline.listeners.v1`). Metadata never registers a capability. |
| `lifecycle.py` | Only `release_descriptor()`: measures `/usr/local/lib/sandbox/releases/<rev>` (root ownership, no links, prepared executables, actual `runtime_revision`). |
| `provider.py` | `installed_release(binding)`: returns fixed executable paths only when the current service binding matches the root registration and the measured release. See [089-release-provider-contract.md](089-release-provider-contract.md). |
| `admission.py` | Managed maintenance admission check (closed unless root `admission.json` opens it). Not wired into the HTTP server. |
| `http.py` | `GET /hosting/installation` handler body. Not mounted. |
| `discovery.py` | Tokenless client for that route; accepts only a tailnet IPv4 endpoint and a full schema1 envelope. |

Security invariant: a valid release descriptor or extension descriptor grants
no execution capability. `installed_release()` requires, in order: current core
authority (`_validate_authority`, which re-reads identity, machine id, live
service marker and policy), a root registration equal to that binding, and a
release whose measured source equals the registration's revision, bundle digest
and source revision. Authority is checked again before returning.

Changes taken from the uncommitted working tree:

- `ownership_marker` is part of the root registration and is checked by both the
  provider and the managed binding read.
- Managed policy and extension metadata are read through `RootDirectory`
  instead of path-based `_directory`/`_read`.
- `RootDirectory.read_bytes`/`write_bytes` (with optional group for a
  group-readable registration); `read`/`write` are thin JSON wrappers.
- `front_door` type check in the listener extension.
- `discovery.py` (new). The tests for it are new in this port.

Tests: `tests/test_installation_{admission,binding,discovery,extensions,http,provider,release,root_store}.py`.

## Deferred

Each item below changes live composition, a host, or a running service and
needs its own review before it lands.

1. Owner release registration (`registration.py`, WIP). Root writes
   `/etc/sandbox/installation.json` for an existing owner service after
   observing the systemd user unit's PID, its process start time, the listener
   owner and a discovery read, twice. Depends on `fencing.OWNER_UNIT`,
   `lifecycle.render_unit` and `LinuxHost`. Until it lands the provider refuses
   everywhere.
2. Release staging (`releases.py`, WIP). Root extracts an approved archive with
   a pinned digest into `.stage-<random>`, rejects links, special files, setuid
   bits and machine state, measures `runtime_revision`, fsyncs and renames.
3. Managed lifecycle (`lifecycle.render_unit/plan/apply`, `managed.py`,
   `transaction.py`, WIP). Plan-bound install/update/remove with
   a root journal under `/var/lib/sandbox-installation`; interrupted effects need
   explicit reconciliation, never a retry. Also the `RootDirectory` link
   selector helpers (`read_link`, `select_link`, `remove_link`, `remove`) for the
   `current` release selector.
4. Writer fencing (`fencing.py`, `maintenance.py`, `tool_guard.py`,
   `RootDirectory.check_anchor`; commit `7a96cd8e6`). Shared installation lease
   held by CLI, MCP tool calls, HTTP effects and the job supervisor; exclusive
   lease for lifecycle. Touches `sandbox/cli.py`, `mcp/wp-server/server.py`,
   `mcp/wp-server/composition.py` and `sandbox/jobs/supervisor.py`.
5. Live wiring (commit `7e2e3b3f6`, `6c4189078`): mount `http.py` and
   `admission.py` behind ControlGate, the `sb installation` command (adds one to
   the command count in `tests/test_architecture_boundaries.py`; the WIP tree
   extends `sandbox/commands/installation.py` with lifecycle subcommands), the
   managed guard in `sb uninstall`, `installation initialize` in the remote
   service installer (`sandbox/core/_remote.py`), and the WIP refusal of
   automatic CLI dependency bootstrap inside a managed release
   (`sandbox/core/_config.py`).
6. Migration (`migration.py`, `inventory.py`, `recovery.py`, WIP; tests
   `test_installation_migration_preflight.py`,
   `test_installation_legacy_retirement.py`). `recovery.py` is the root broker
   child for encrypted off-host recovery. Owner-to-managed preflight
   reports active jobs, unresolved leases, inventory conflicts and destination
   capacity. Needs read-only projections in `sandbox/jobs/registry.py` and
   `sandbox/workspaces/repository.py` from the WIP tree. Always reports
   `ready: false` until writer exclusion and cutover adapters exist.

## Cutover order (when the deferred items land)

1. Pin client and server revisions; confirm protocol compatibility through
   `sb remote service status`.
2. Stage one immutable, dependency-prepared release (item 2).
3. Register it for the running owner service (item 1); the provider then
   succeeds for that service only.
4. Land fencing and admission (items 4 and 5) with admission closed by default.
5. Run migration preflight (item 6); refuse on any active writer, lease,
   conflict or capacity shortfall.
6. Activate with one request ID for staging, verification, activation and
   recovery. Exactly one service owner is active, with admission closed until
   existing workloads are verified. After new or uncertain writes, rollback to
   the old source refuses; reconcile and plan a forward repair.

No step above is authorized by this document. Root ingress (nginx/xCloud on
80/443) and shared workloads stay protected throughout.
