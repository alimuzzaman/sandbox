# Miu Management and RexEnv Integration — Planning & Contracts

**Provenance**: Distilled from retired Spec Kit branch `origin/feat/miu-rexenv-integration` (`d8b79295d`, 2026-11-08/09). Preserved under `docs/plans/` after Spec Kit retirement so the remote branch can be deleted safely without touching frozen `specs/`.
**Status**: Design & contracts only (PRD readiness: `PASS`; Sandbox implementation and live Linux qualification: **not started**). No runtime readiness, installation, or production change is claimed or authorized by this document.

## 1. Problem, Scope & Non-Goals

Provide one supported Sandbox operational entry point for:
1. **RexEnv** as an explicitly selectable, first-class local/headless WordPress runtime alongside the existing Docker/Caddy default.
2. **Miu** complete service lifecycle management (install, configure, dashboard access, GitHub App connection, QA runs, evidence, upgrade, recovery, and scoped removal), backed by authenticated upstream management APIs contributed via an authorized fork and PR (`akashmdiu/miu#1`).

### Non-Goals
- Replacing Docker/Caddy as the implicit default or silently migrating existing projects.
- Moving production services, existing data, or credentials as a side effect.
- Treating RexEnv as a generic replacement for arbitrary Compose applications.
- Claiming arbitrary PR code is contained by a shared service user, a WordPress HTTP denylist, or an agent prompt.
- Reimplementing Miu's dashboard, QA workflow, or RexEnv's site engine inside Sandbox.
- Automatically adopting, replacing, or deleting unowned installations or data.
- Shipping a partial runtime release hidden behind a feature flag.

### Upstream & Candidate Pins (as of 2026-11-09)
- **Miu upstream prerequisite**: Draft PR `https://github.com/akashmdiu/miu/pull/1` at head `77d67bcc90e1e88d86161fe4dc9ef48906229708` implementing `/management/v1` (GET health/capabilities/app; POST requests with `Idempotency-Key`; GET request list/detail/evidence/result; POST request cancellation; SQLite `RequestStore` on Node >= 22.13; 92 management tests passing on Node 24/26 on macOS). Remaining gaps before Sandbox integration: independent final-head review of cleanup fix, upstream approval/merge, installed-revision attestation, and verified GitHub App create/adopt/grant inspection.
- **RexEnv candidate pin**: `v0.9.7` at commit `2e92c00bd927825f1bb818a0bd47a851a0dae27b` (not moving `master` `38cb0d7`). Initial qualification target is **Ubuntu 24.04 headless only**; other platforms require separate qualification.

## 2. User Stories & Functional Requirements (FR-001 to FR-025)

1. **US1 — Operate a WordPress project with RexEnv (P1)**
   - **FR-001**: Explicit per-project RexEnv runtime selection; Docker remains default.
   - **FR-002**: Report support, build provenance, qualification, host trust classification, and per-capability readiness (`available`, `unqualified`, `denied`, `unknown`) before side effects.
   - **FR-003**: Durable, unambiguous 1:1 mapping between registered project and exact RexEnv `site_id`; ambiguous mappings block mutation.
   - **FR-004**: Qualified core WordPress lifecycle: create, reconcile, start, stop, inspect, execute, test, snapshot, restore, reset, and remove owned resources.
   - **FR-005 / FR-006**: Explicit database vs. file snapshot coverage; never label DB-only or partial capture as a complete baseline. Restore identifies the restore point, retains it across subsequent snapshots, preserves unrelated sites/unowned resources, and verifies post-restore state.
2. **US2 — Manage the Miu service and dashboard (P1)**
   - **FR-009**: Distinguish `managed`, `adopted`, `unowned`, and `unknown` installations; require explicit review and consent before adopting or modifying pre-existing resources.
   - **FR-010 / FR-011**: Manage support inspection, install/configure/upgrade/recover/remove proposals and confirmed apply, dashboard access, health/version inspection, runs, and retained evidence through supported, authenticated, scoped Miu management interfaces — never private credential/session files or scraped human dashboard sessions.
   - **FR-012**: Retain access to QA run status, verdict, pinned revisions, and bounded evidence without reimplementing Miu's dashboard or QA method.
3. **US3 — Connect a GitHub App and run authorized QA (P1)**
   - **FR-013 / FR-014**: Separate reviewed create vs. adopt flows; disclose connected identity, callback origin, repository grants, and external-write scope before consent; human consent stays in Miu; Sandbox never captures or exposes setup codes, tokens, or private keys.
   - **FR-015 / FR-016**: Report-only default; comments, publication, App registration, and grant changes require separately recorded authorization for the exact action and identity. Missing/revoked/insufficient App grants never fall back to host `gh`, env vars, saved tokens, or ambient GitHub identity.
   - **FR-017**: Each accepted QA run binds repository, PR, pinned 40-char base/head SHAs, attributable sites, verdict, bounded evidence, and cleanup state.
4. **US4 — Recover interrupted and unsafe operations (P1)**
   - **FR-007 / FR-008 / FR-018**: Every mutation carries a stable `request_id` and canonical intent. Exact replay resolves the existing operation; changed intent conflicts. Duplicate delivery, lost replies, timeout, cancellation, restart, and output pressure never silently duplicate accepted work or release sites, leases, or cleanup authority while work may continue (`unknown_effect` retains reservations without PID/time takeover).
   - **FR-019**: Refuse untrusted PR code execution before launch unless suitable independent containment or an eligible prior trust classification exists; label shared-host execution truthfully.
   - **FR-022 / FR-023**: Upgrade/recovery/reset/removal proposals disclose affected and preserved resources, active work, consent, and recovery limits before confirmation; failed/interrupted operations preserve unowned resources and report partial/unknown outcomes truthfully.
5. **US5 — Coexist safely with existing host services (P2)**
   - **FR-020**: Disclose capacity, ownership, and resource attribution without claiming unmeasured resource savings.
   - **FR-021**: DNS, routing, TLS, certificates, listeners, host services, project data, and credentials stay separately scoped; conflicts refuse before mutation and never trigger implicit takeover or global service stop.
   - **FR-024 / FR-025**: Headless Ubuntu 24.04 qualification and verified CLI + applicable MCP evidence with matching docs are mandatory release gates.

## 3. Data Model & Operation Contracts

### Core Entities
- **Project Runtime Selection**: `project_id`, `runtime` (`docker` default | explicit `rexenv`), `runtime_config`, unique `site_id`, `qualification` (missing/stale = `unknown`).
- **Managed Site & Host Resource**: `site_id`, `project_id`, exact RexEnv build/provenance, owner state (`managed | adopted | unowned | unknown`), health/capabilities, site path, data coverage; host resources (listener, route, resolver, certificate, service, account, data) record owner and dependencies.
- **Operation & Lease**: caller-stable `operation_id`, principal, canonical intent digest, operation kind, exact target, budget, state (`accepted -> starting -> running -> succeeded|failed`, or `-> cancel_requested -> cancelled` only after cessation + cleanup proof; uncertain external effect -> `unknown_effect` retaining lease/capacity).
- **Snapshot / Restore Point**: `snapshot_id`, exact `site_id` and `project_id`, capture time, DB export reference/checksum, owned-file manifest, per-component coverage (`complete | partial | unknown | corrupt | retained`), restore result.
- **Managed Miu Service & Principal**: ownership, exact build/API schema version, provenance, health, dashboard origin, active operations; principal holds opaque id, salted secret digest, explicit scopes (`health:read`, `app:read`, `runs:submit`, `runs:read`, `runs:cancel`, `evidence:read`, `runs:publish`, `runs:trusted`), and owner/repo allowlist.
- **GitHub App Connection & QA Run**: App identity, callback origin, installation/repo grants, separate external-write authorizations (keys remain Miu-owned); QA run binds operation id, repo, PR, pinned base/head SHA, mode, trust decision, principal, sites, verdict, bounded path-safe evidence, cleanup state.

### Operation & Security Rules
- Authentication required on every Miu management request, including loopback; credential/revocation state re-read per request.
- Miu-local CLI provisions/revokes principals with secret input on **stdin only** (never argv); private directory and owner-only files; reject symlinks, non-regular files, loose modes, foreign ownership; no remote root shell or installer/uninstall HTTP endpoint.
- Miu `RequestStore` atomically inserts principal + request identity/intent and reserves the single host run slot before launch (10,000-request finite retention; fail closed when full).
- Proposal/inspect operations are read-only; confirm binds the reviewed proposal and its resource/version digest (stale proposals require re-review).
- Typed secret-free refusals before effects for unsupported platform/build, unknown ownership, stale proposal, resource conflict, insufficient capacity, stale/revoked grant, repo/revision mismatch, unsafe execution, unknown prior operation, incomplete snapshot mechanism, or unsupported cancellation/cleanup proof.

## 4. Planned Sandbox Module Boundaries

| Concern | Planned Owning Files | Boundary Contract |
| --- | --- | --- |
| Public models & manifest | `sandbox/integrations/models.py`, `sandbox/integrations/manifest.py` | Immutable bounded models; explicit provider/schema manifest. |
| Miu client & service | `sandbox/integrations/miu/client.py`, `sandbox/integrations/miu/service.py` | `/management/v1` only, fixed origin, secret-use transport injection, no cookies/private state/redirects/ambient fallback; preserve `configured`/`unverified`/`unknown` states. |
| Miu lifecycle | `sandbox/integrations/miu/lifecycle.py` | Resource-bound install/configure/upgrade/recover/remove proposals and confirmed apply via fixed host-helper contract; no unpinned downloads; human App consent stays in Miu. |
| Durable metadata | `sandbox/integrations/repository.py` | Private transactional records for proposals, ownership, site bindings, operation intent, unresolved effects; references public project identity (never reads registry JSON directly). |
| RexEnv policy adapter | `sandbox/runtimes/incumbent/rexenv.py` | `RexEnvAdapter.invoke(OperationRequest) -> OperationResult`; verify exact site id/domain/project/root before effects; no global stop or implicit adoption. |
| RexEnv transport | `sandbox/integrations/rexenv/client.py` | Fixed finite CLI/MCP calls on pinned build; site id authoritative; revalidate domain-to-id immediately before mutation; no invented generic exec. |
| Trusted native execution | `sandbox/integrations/rexenv/execution.py` | Scoped WP argv (`site_wp_run`) and separately qualified trusted-shared-host bridge with executable/root/env policy and positive child cessation. |
| Full baseline snapshots | `sandbox/integrations/rexenv/snapshots.py` | Named DB + owned-files baseline via supported RexEnv export/import + existing recovery service; quotas, no symlink traversal, quiescence proof, retained pre-restore point, post-restore verification. |
| Composition & selection | `sandbox/application/context.py`, `sandbox/config/wordpress_runtime.py`, `sandbox/config/descriptors.py`, `sandbox/runtimes/manifest.py` | Explicit `RuntimeBackendRegistry` entry (`incumbent_native` / `trusted_shared_host`); Docker/Caddy default unchanged; read `docs/clean-url-default.md` before network changes. |
| CLI & MCP adapters | `sandbox/commands/{miu,rexenv,manifest}.py`, `mcp/wp-server/tools/{miu,rexenv,manifest}.py` | Thin adapters delegating to shared services; explicit DI (no `app.py` helper namespace or prohibited facades). |
| Shared services | `sandbox/application/job_service.py`, `sandbox/secrets/service.py`, `sandbox/resources/service.py`, `sandbox/recovery/service.py` | Reuse public job, secret-use, resource, and recovery contracts. |

## 5. Known Mechanism Gates & Open Blockers

Source inspection of candidate RexEnv `v0.9.7` (`2e92c00bd927825f1bb818a0bd47a851a0dae27b`) identified two concrete capability blockers that must be resolved before advertising full first-class readiness:
1. **Writer quiescence**: `cli/src/main.rs:275-276` shows per-site stop only stops serving the site while RexEnv services keep running; it does not prove absence of database writers.
2. **Complete DB export**: `src-tauri/src/core/database.rs:163-208` exports tables/views/triggers and omits stored routines/events, using a dump subprocess without an exposed child-ownership contract. Complete baseline capture requires either proving omitted objects absent or using a supported complete export mechanism, plus a reviewed owned-files bridge.
3. **Upstream Miu gaps**: Draft `akashmdiu/miu#1` lacks upstream review/merge, final-head cleanup review, installed-build attestation, and verified App create/adopt/grant inspection.
4. **Live qualification**: No approved disposable Ubuntu 24.04 headless run has been executed yet.

## 6. Execution Phases & Qualification Criteria (SC-001 to SC-008)

Planned single-release phases (T001–T032 in the archived task breakdown):
1. **Phase 1 (Setup & upstream prerequisite)**: Finalize Miu PR #1 review/pin (T001 done as draft; T002 open) and confirm exact RexEnv `v0.9.7` transport, native execution policy, and snapshot quiescence contract (T003).
2. **Phase 2 (Shared foundation)**: Models/manifest, private transactional repository, composition with public shared services (T004–T006).
3. **Phase 3 (US1 — RexEnv runtime)**: Transport, policy adapter, trusted native execution, full baseline snapshots, runtime registration, CLI/MCP (T007–T012).
4. **Phase 4 (US2 — Miu service)**: Upstream attestation/lifecycle inspection, bounded Miu client, service projection, proposal/confirm lifecycle, CLI/MCP (T013–T017).
5. **Phase 5 (US3 — GitHub App & QA)**: Upstream verified App create/adopt, Sandbox App proposal/status, idempotent pinned QA operations, trust/publication bindings (T018–T021).
6. **Phase 6 (US4 — Recovery)**: Read-only reconciliation, partial-effect projections, lease/recovery-set bindings, reviewed upgrade/reset/removal recovery (T022–T024).
7. **Phase 7 (US5 — Coexistence)**: Opt-in ingress/resolver conflict preflight, capacity/attribution projections (T025–T026).
8. **Phase 8 (Docs, live qualification & gates)**: Documentation (`README.md`, `docs/miu-rexenv.md`, `skills/sandbox-cli/SKILL.md`), approved disposable Ubuntu 24.04 CLI+MCP qualification, focused regressions (`tests/test_rexenv_*.py`, `tests/test_miu_*.py`), and independent review (T027–T032).

### Mandatory Release Acceptance Gates
- **SC-001**: Two independent RexEnv projects complete the full core lifecycle with 100% accurate targeting and zero neighbor mutation.
- **SC-002**: 100% of restore tests distinguish DB vs. file coverage; full baseline restores both and retains the restore point.
- **SC-003**: 100% of interrupted operations resolve by original identity without duplicate sites, services, or QA runs.
- **SC-004**: 100% of unauthorized-write cases perform zero external comments, publications, App registrations, or grant changes.
- **SC-005**: 100% of unsafe PR cases refuse before code execution with zero ambient credential fallback.
- **SC-006**: Qualified Ubuntu 24.04 headless host completes service inspection, dashboard access, QA run, evidence review, upgrade recovery, and scoped removal without desktop login.
- **SC-007**: 100% of coexistence tests leave neighboring projects, hostnames, trust settings, and unowned resources unchanged.
- **SC-008**: Administrators observe explicit proposals/outcomes, exact managed build, and exact connected GitHub identity for every relevant action.
