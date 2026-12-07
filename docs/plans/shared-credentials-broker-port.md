# Shared Server Credential Broker Port — Contracts & Enablement Checklist

**Provenance**: Ported from `origin/feat/shared-server-secret-use` (`6304c8978`) and reconciled with the 8 dirty/untracked WIP files from worktree `feat-shared-server-secr-3100d28fb3786765` (`sandbox/hosting/shared_credentials/{application,owner_authentication,profiles,resolver,service,runtime_plans}.py`, `sandbox/secrets/service.py`, and `contracts/runtime-plans-v1.md`). Preserved under `docs/plans/` after Spec Kit retirement without touching frozen `specs/` or `.specify/`.

**Status**: **GATED / DISABLED BY DEFAULT** (`sandbox.hosting.shared_credentials.BROKER_PUBLIC_DISPATCH_ENABLED = False`). Public CLI dispatch (`sandbox/cli.py`, `sandbox/commands/hosting.py`, `sandbox/commands/host_stack.py`, `sandbox/hosting/server_cli_dispatch.py`), MCP (`mcp/wp-server/`), and control protocol shapes (`CONTROL_PROTOCOL_SPOKEN = 31`, `sandbox/remote_runtime/control_shapes.json`) do NOT advertise or enable the registered-profile broker until Phase 2 sibling-stack wiring and live runtime acceptance are complete.

---

## 1. Ported Scope & Security Invariants

### Modules ported
- `sandbox/hosting/shared_credentials/`:
  - `__init__.py` (`BROKER_PUBLIC_DISPATCH_ENABLED = False`)
  - `ports.py` (narrow fail-closed protocol/adapter seams to sibling stacks)
  - `models.py` (closed, immutable nonsecret intent and request-scope models)
  - `authentication.py` (in-process `AuthenticatedControlReceipt` with distinct `token`, `tailnet`, and `owner-peer` provenance)
  - `owner_authentication.py` (kernel-authenticated owner-peer bridge; delegates policy validation to installation binding without hardcoded operator allowlist)
  - `profiles.py` (`HostingProfile`, `normalize_hosting_profiles`, `registered_profiles`, supporting canonical `"personal"` owner source)
  - `admission.py` (`CredentialAdmissionService`, `CommittedCredentialReceipt`, `require_committed`, `require_succeeded_operation`, `prepare_target`, `require_target_preparation`)
  - `broker.py` (`RegisteredCredentialBroker`, `_compose_registered_broker`, private preflight proofs and grants)
  - `service.py` (`held_credential_execution`, `credential_effect_boundary`, `LifecycleEffect`, `lifecycle_effect_boundary`, `require_current_consumer_effect`, local `terminal_status()` cancellation probe)
  - `consumers.py` (`CloudflareRecordAction`, `CloudflareRecordConsumer` — single fixed API request per checkpoint, no ambient fallback)
  - `application.py` (`RuntimeAction`, `RuntimeEnvironmentConsumer`, `ready_condition` support, bounded `_observe_ready` state-only inspection, `cancellation=checkpoint`)
  - `runtime_plans.py` (`RuntimeRecipientPlan`, `compile_runtime_plan` — deterministic single-service Compose compilation with zero credential reads)
  - `runtime_credentials.py` (process-private per-operation generated value bag for runtime recipients only)
  - `manifest.py` (process-local fixed consumer registry `_bind_fixed_consumers`, `require_consumer`)
  - `native_locks.py` (`hold_native_mutations`, `require_native_mutations` over `RecoveryRepository.target_mutation_port("shared_credentials")`)
  - `resolver.py` (`RegisteredCredentialResolver`, quoted-path-safe `git ls-tree -r` verification without NUL corruption)
  - `recipe_registration.py` (`render_named_recipe`, `register_recipe` via registry CAS)
- `sandbox/hosting/credential_selection.py` (pure nonsecret selection/declaration parser and static/disabled result types)
- `sandbox/jobs/credential_operations.py` & `sandbox/jobs/credential_preparations.py` (additive extension schema 1 inside the jobs SQLite repository; job schema stays at version 7)
- Additive internal hooks:
  - `sandbox/jobs/registry.py` (`initialize_schema` in `_migrate`, `JobRepository.credential_operations()`)
  - `sandbox/config/secrets.py` (lazy `hostingProfiles` normalization)
  - `sandbox/secrets/context.py` (lazy `hosting_profiles` registration and Infisical `authorityDigest` extension only when `hostingProfiles` are configured)
  - `sandbox/secrets/service.py` (`hosting_profiles` attribute and `_hosting_snapshot` on dedicated `surface="hosting"` gated by registered hosting profiles)
  - `sandbox/project_registry/json.py` (`RegistryUpdateConflict`, `@serialized_lifecycle update_if_current`)
  - `sandbox/core/_hosting.py` (`"shared_credentials": "hosting.shared-credentials.v1"` in `TARGET_MUTATION_CAPABILITIES`)

### Preserved Security Invariants
1. **No secret leakage**: Provider secret values never enter argv, public receipts (`OperationEvidence.public()`), retained ledger rows, prepared intents, error messages, or logs.
2. **Distinct actor provenance**: `token` (`service_principal`), `tailnet` (`login`, `node`), and `owner-peer` (`owner:<installation_id>:<uid>`) produce disjoint canonical `principal_id` tuples and cannot resume each other's operations.
3. **Unknown-effect preservation**: Any crash, timeout, cancellation, or authority revocation during an effect preserves the original operation row, retains the `effects_unknown` state and fence, and never issues a second claim token for silent replay.
4. **Deferred public success**: Internal `SUCCEEDED` transitions report `status="effects_unknown"` / `code="credential_publication_unknown"` publicly until `publish_success` records retirement after verifying live terminal authority.
5. **Fail-closed sibling seams**: Missing sibling-stack modules (`sandbox.installation.binding`, held writer, owner peer/target/endpoint adapters) fail closed with bounded error codes rather than substituting stubs or ambient owner context.

---

## 2. Phase 2 Sibling-Stack Wiring Seams (`ports.py`)

All cross-stack imports live in `sandbox/hosting/shared_credentials/ports.py`. No files were created under `sandbox/installation/`, `sandbox/hosting/baselines/`, or `sandbox/hosting/owner_*`.

| Seam Protocol (`ports.py`) | Owner Stack | Target Module(s) & Symbols | Fail-Closed Code When Absent |
|---|---|---|---|
| `InstallationBindingPort` | Stack 1 | `sandbox.installation.binding`: `read_installation_binding(home=...)`, `validate_current(binding, home=...)` | `credential_installation_adapter_unavailable` |
| `HeldWriterPort` | Stack 3 | `sandbox.hosting.canonical_held_writer` (fallback `sandbox.hosting.baselines.held_writer`): `HeldWriterBinding`, `require_held_writer(proof, expected=...)` | `credential_held_writer_adapter_unavailable` |
| `OwnerPeerAdmissionPort` | Stack 3 | `sandbox.hosting.owner_job_admission.OriginalPeerAdmission`, `sandbox.hosting.owner_peers.AuthenticatedOwnerPeer` | `owner_peer_admission_unavailable` |
| `OwnerTargetPort` | Stack 3 | `sandbox.hosting.owner_targets`: `read_registered_owner_target(name=...)`, `require_current(hosted)` | `credential_owner_target_adapter_unavailable` |
| `OwnerEndpointPort` | Stack 3 | `sandbox.hosting.endpoints.local.{owner_local, require_current}`, `sandbox.hosting.endpoints.authority.CanonicalTarget`, `sandbox.hosting.endpoints.repository.{owner_repository, owner_state_key}` | `credential_owner_endpoint_adapter_unavailable` |

**Phase 2 stitch**: Once Stack 1 and Stack 3 land those modules (or publish final paths), verify the imports in `sandbox/hosting/shared_credentials/ports.py` match (a <=5-line edit if any module path changed) and add integration tests exercising the live wired seams.

---

## 3. Contract: Registered Runtime Plans v1 (`contracts/runtime-plans-v1.md`)

Preserved verbatim from the WIP contract artifact (`specs/086-shared-server-secret-use/contracts/runtime-plans-v1.md`):

`sandbox.hosting.shared_credentials.runtime_plans.compile_runtime_plan` compiles nonsecret server registration metadata into a frozen `RuntimeRecipientPlan`. Compilation reads the reviewed Compose source and Git objects. It never reads credentials, creates an intent, stages a file, starts a container or grants an effect. A successful compilation is not installed capability or readiness proof.

### Registration and source binding

The resolver supplies the actual owner, project, environment, target name, registered source and checkout roots, and measured source tree. These arguments are server metadata. A client request cannot supply replacement path authority.

Each runtime consumer has exactly this registration, with only `parameters` optional:

```json
{
  "kind": "runtime_env",
  "compose_relative": "compose.yml",
  "compose_digest": "<64 lowercase hexadecimal SHA-256 characters>",
  "service": "app",
  "image": "registry.example/app@sha256:<64 lowercase hexadecimal characters>",
  "slots": ["DATABASE_PASSWORD"],
  "parameters": {"PUBLIC_HOST": "app.example.test"}
}
```

Unknown registration fields fail. Consumer IDs are bounded single path segments. Source paths use the resolver's relative-path policy, which rejects traversal, `.git` and secret env-file paths. The source file must be regular, single-linked, owner-held, non-symlinked and protected from group/world writes. The read is bounded to 1 MiB and checked for concurrent changes. Its bytes must match both the registered SHA-256 and the regular committed Git blob at `source_tree:compose_relative`. Git reads use the resolver's explicit nonsecret environment and bounded object-read runner. There is no checkout, filter, hook, network or inherited owner environment involved.

The standard safe YAML parser rejects aliases, anchors, tags, duplicate keys, excessive nesting and excessive node counts. The document accepts only `version`, `name`, `services`, `volumes` and `networks`. At most 128 services are accepted. The selected service must have exactly the registered digest-pinned image. Build contexts, env files, extends, develop, configs, secrets and unknown service directives fail the closed service-field policy.

### Explicit environment and parameters

`slots` contains at most 128 unique safe destination names. An empty list is valid for a dependency service that needs no credentials. Every selected slot must exist in the selected service's environment with exactly `${SLOT}` as its value. The compiler never reads its value or substitutes it.

Environment maps and `NAME=VALUE` lists are accepted. Lists normalize to maps, reject duplicate names and require `=` on every entry. Bare inherited names, null values, booleans and nested environment values fail. Extra string and finite numeric values remain explicit nonsecret settings. Environment keys are bounded shell-style names. Literal container settings such as `PATH` may exist; they cannot become parameter names or credential slots.

`parameters` is a nonsecret map with at most 128 entries. Its names use the credential slot safety policy, so loader, shell and Docker/Compose control names are denied. Parameter names cannot overlap secret slots. Each string is at most 4 KiB in UTF-8 and contains neither NUL nor a dollar sign.

Only exact `${NAME}` references can substitute registered parameters into selected nonsecret values and retained resource declarations. Unknown names, ambient `$NAME`, default/error operators, escaped dollars and all other dollar forms fail. Mapping keys never interpolate. Each expanded string is bounded to 64 KiB and the final manifest to 1 MiB. Unrelated services are discarded before parameter substitution, so their credential placeholders cannot leak into this recipient's Compose configuration.

### Runtime custody and compiled bytes

The compiler retains the selected service's reviewed literal settings, including command, entrypoint and healthcheck. These remain committed image configuration, not a caller-supplied executable or arbitrary command API. No command is run by the compiler. The closed service field list also denies devices, added capabilities, lifecycle hooks, volume inheritance and unknown execution adapters.

Mounts may use declared project-scoped named volumes or anonymous volumes. Host binds, socket targets, custom volume names, external volumes, volume driver options and non-local volume drivers fail. Declared networks must be internal Compose resources using the bridge driver. Host networking, shared PID/IPC namespaces and privileged operation fail. The only accepted security options are the explicit no-new-privileges forms. Declared top-level volume/network metadata remains in the compiled document. Resource and mount checks run after parameter substitution.

The output is deterministic UTF-8 JSON containing exactly one service and the retained volume/network declarations. JSON is valid Compose input. It carries only the selected recipient's secret references. `depends_on` is removed because the dispatcher must enforce the returned dependency metadata while holding the operation's actual effect authority. The source document's project name does not choose the execution project.

`compose_project` comes from `hosting.destroy.compose_name(project, environment)`. The future staging path is `owner.home/runtime/hosts/project/environment/credential-compose/consumer_id.json`. `compose_digest` measures the compiled bytes. Owner UID and engine socket come from the actual owner record. Compilation does not require this future file or the runtime socket to exist. It does not install, stage or modify either one.

### Dependency and readiness metadata

`dependencies` is a sorted tuple of `(service, condition)` pairs from the selected service's actual source `depends_on`. Short lists mean `service_started`. Long entries accept `service_started`, `service_healthy` and `service_completed_successfully`. References must name a different existing source service. Duplicate short entries fail. Optional dependencies and restart propagation fail because the returned metadata does not represent those policies.

Readiness derives from all source dependents of the selected service, including services not emitted in its compiled bytes. Started is the default. A healthy or successful-completion requirement takes precedence over started. Healthy and successful-completion requirements together fail as incompatible. Healthy requires an enabled, declared `CMD` or `CMD-SHELL` healthcheck. Compilation never executes that healthcheck or claims the service is ready.

The resolver and dispatcher must require every dependency to have a registered runtime recipient, reject duplicate ownership and dependency cycles, order the actual recipient effects, and wait for the required observed condition. A metadata edge is not readiness evidence. These cross-recipient checks are outside this per-recipient compiler.

### Intent binding and effect boundary

`plan.consumer(intent)` accepts only the actual full `CredentialIntent` type. It builds `RuntimeAction` with the measured bytes' destination and digest, owner custody, selected slots, readiness condition and the original requested deadline. It binds `RuntimeEnvironmentConsumer` to `intent.intent_digest()` and requires its exact destination mappings, revision and purpose to match. No actor, receipt, dummy intent or inferred admission is manufactured.

The staging owner must use the actual 085 source authority and credential effect checkpoint to write these bytes. The consumer must remeasure that staged file and enforce owner/engine custody and the live checkpoint before execution. The dispatcher must preserve deadlines, cancellation, fences and unknown-effect handling through staging and each dependency effect. This contract supplies metadata for those mechanisms; it does not replace them.

Source-only implementation is not evidence of installed availability. Runtime acceptance, native broker compatibility and real readiness observations remain separate release gates.

---

## 4. Spec 086 Integration & Enablement Checklist (Phase 2+)

None of the items below are completed by this gated Stack 2 port. Enabling public dispatch requires every item to pass in order:

- [ ] **Stack 1 wiring**: Land `sandbox/installation/binding.py` (`read_installation_binding`, `validate_current`) and verify `ports.load_installation_binding_port()` binds cleanly.
- [ ] **Stack 3 wiring**: Land canonical held-writer, owner-peer admission, registered owner target, and owner endpoint adapters; verify all `ports.load_*` helpers resolve cleanly with zero fallback stubs.
- [ ] **ControlGate & HTTP route integration**: Add `ControlGate.admit_request(...)` in `mcp/wp-server/tailnet_access.py`, retain `request.state.control_receipt` in `mcp/wp-server/server.py`, and register credential operation routes behind explicit capability negotiation.
- [ ] **Cross-recipient runtime DAG dispatcher**: Require every `RuntimeRecipientPlan.dependencies` edge to resolve to a registered runtime recipient, reject duplicate service ownership and cycles, stage measured Compose JSON under `LifecycleEffect.STAGE_RUNTIME`, and execute dependencies in topological order while enforcing observed readiness and deadlines.
- [ ] **CLI & protocol negotiation**: Bump `CONTROL_PROTOCOL_SPOKEN` and update `sandbox/remote_runtime/control_shapes.json` via `python -m sandbox.remote_runtime.shapes --write` when adding negotiated `--credential-scope server` dispatch to `sandbox/cli.py`, `sandbox/commands/hosting.py`, and `sandbox/commands/host_stack.py`, preserving backward refusal on older installations and `personal-local` parity.
- [ ] **Decision record & independent review**: Author a `docs/decisions/NNNN-*.md` record for the protocol/broker enablement change and complete independent review against `contracts/runtime-plans-v1.md` and Spec 086 invariants.
- [ ] **Live Linux runtime acceptance**: Verify real owner-service execution, real Docker Compose readiness observation, Infisical/dotenv provider custody, cancellation/unknown-effect fencing, and zero secret leakage in logs/receipts on an authorized target host before flipping `BROKER_PUBLIC_DISPATCH_ENABLED = True`.
