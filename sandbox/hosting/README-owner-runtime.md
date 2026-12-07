# Owner runtime source contracts, version 1

These modules are source composition, not installed readiness. No handler is
registered by importing them. Public admission and lifecycle installation remain
in progress, so `host status --here` continues to refuse.

`owner_targets.read_registered_owner_target(*, name)` returns a sealed
`RegisteredOwnerTarget` from the current owner stack registry, host lifetime
identity, measured rendered manifest and clean recorded source checkout. It
includes the canonical target, copy/incarnation, source commit/tree and the
actual owner replica repository/key. `require_current(target)` rereads these
bindings. Missing identity refuses without initializing it. This reader does
not claim complete controller alias coverage or an artifact delivery digest.

The lifetime store assigns a generic `target_binding` at a fresh claim for
every stack, including Hub-only stacks. A declared WordPress baseline uses the
same host incarnation. A client never chooses either binding: the store drops
any binding a claim carries (re-claims and restores echo records it returned)
and keeps or assigns its own.
Existing records without genuine host identity need an explicit lifecycle
adoption; a metadata read never fabricates one. Credential-backed first creation
must use retained preparation before preflight and admission, then a private
claim adopting exactly that receipt-bound identity. The legacy random fresh
claim is not a substitute for this sequence.

`owner_authority.read_current_owner_authority()` reads and revalidates genuine
089 installation identity. Effects require the actual installed verifier's
`hosted_owner_writer_v1: 1` capability. `OwnerListenerAuthority.from_supervisor`
takes a real held AF_UNIX listening socket and a registered target. An accepted
socket is authenticated by `owner_peers.authenticate_owner_peer`. These objects
cannot be reconstructed from socket paths, persisted FD numbers or JSON peer
credentials. Root release and listener provisioning remain installation work.

`owner_job_admission.OriginalPeerAdmission.from_authenticated_peer` requires
that concrete peer, a typed request/target, original job ID and the dispatcher's
fixed reconstruction of the expected invocation. It compares retained source,
invocation digest, kernel child PID/start/boot identity, cancellation and original
finite deadline. `require_original_peer_admission(admission)` returns the actual
`OwnerJobOperation` retaining that same admission. The admission exposes `.peer`
and `.installation_binding` with current checks. `.initiating_control_receipt`
is `None` for this owner-peer path. A real initiating ControlGate receipt must be
preserved in its actual authenticated control admission, never converted into a
fabricated tailnet actor. This is owner authority, not a Miu agent run grant.

`owner_writer.compose_registered_owner_writer(operation, *, gate,
credential_receipt=None, intent=None, native_mutations=None)` owns the generic
existing-target writer scope. Apply requires the real 086 committed receipt,
exact intent and actual registered native repository/key set. The native set is
held before canonical lease acquisition and reused by 086 without double flock.
Other writers hold the existing owner replica key before the canonical lease.
Durable job request IDs now use the same bounded colon-capable replay grammar
as hosted admission; generic job kind, remote and workspace names stay separate.
The original job deadline bounds both paths. Final success is only requested by
the caller; publication follows credential scope/proof exit and current runtime
checks. Unknown outcomes retain the fence and lease.

The WordPress `baselines.factory.compose_original_owner_writer` consumes that
same core and strengthens completion with actual installed worker/listeners,
fixed topology, guard and storage readiness. Hub-only completion uses the fixed
generic Compose observer and has no WordPress service/guard/archive dependency.
A declared baseline cannot complete through the generic observer.

`owner_plans.read_planned_owner_target(resolver, *, selection)` uses the actual
registered recipe reader before actor/preflight. `OwnerRecipeSelection` pins
project/profile/environment/source/name and exact registration revision. The
sealed plan includes measured template/rendered manifest bytes and native
bindings. `OwnerPreparationRequest` has no runtime copy/incarnation and cannot
enter a writer factory. Its `OriginalPeerAdmission` still authenticates the
original kernel child, registered source, retained invocation and deadline.
All admitted Tailscale humans retain full owner policy. These are automatic
correctness checks, not per-controller or per-person approvals.

After preflight and committed admission,
`read_prepared_owner_target(receipt, *, intent, plan)` rechecks the exact retained
preparation. `bind_prepared_owner_operation(admission, *, target)` creates the
actual original `OwnerJobOperation` carrying those server-allocated identities.
`compose_prepared_owner_writer` consumes it under the same native/canonical
scope as existing targets. `writer.claim_target(claim_request)` owns its held
proof internally and adopts exactly that receipt-bound incarnation. The full
claim data must match the original fixed worker's `--input-digest`. No caller
map or evidence record is a grant. Exact claim replay is read-only; conflicting
or unknown original state cannot be silently replaced.

New host records retain nonsecret original job/request/operation/intent and
claim digests. The gate also retains the genuine original job ID for new
writers. Older records remain explicit missing/unknown evidence; they neither
authorize recovery nor prevent a separately named, independent recipe/target.
The known legacy GS attempt is not retried or destroyed by these readers.

`owner_apply.publish_registered_source(writer)` publishes only the measured Git
commit/subtree under held source authority. `stage_registered_manifest(writer)`
creates only the fixed named manifest from the pinned nonsecret bytes after
claim/admission. Existing different files refuse. Provider values never enter
these staging ports; fixed 086 consumers own runtime delivery separately.

Final runtime checks happen while the native scope is held. Effects then close,
all credential/proof/native contexts exit and revalidate, and only then can the
factory publish completion. `writer.require_completed()` is a private-issued,
same-process/thread observation after factory exit; `require_current()` remains
refused. It revalidates original job, full binding, source/target, current receipt,
canonical lease and the exact completed gate generation. It cannot consume or
start an effect. `retire_completed(receipt=None)` requires 086's separate genuine
terminal observer for credential operations before retiring the exact lease.
Unknown retirement retains denial. `withhold_success()` denies the same completed
generation if final durable acknowledgement fails after retirement. Historical
completion and current safety remain separate. A retained terminal owner is
never inserted into live writer tokens.

The fixed owner peer deadline is also bounded by the actual Linux child's
boot-relative process start and original duration. Wall-clock rollback or a new
admission cannot renew it. Kernel time/identity are explicit fixture ports in
local source checks; actual Linux acceptance remains outstanding.

Remaining integration: actual public retained-job dispatcher/CLI, installed
protected listener/immutable release assembly, generic runtime consumer compiler
and complete lifecycle dispatch, plus the Miu guard/baseline/public status bridge.
No READY or installed acceptance is claimed from these source components. The
fresh source security review and bounded runtime acceptance are separate gates.
