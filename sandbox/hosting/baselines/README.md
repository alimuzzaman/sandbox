# Hosted site baseline authority

This package is in progress for feature 085. It contains strict immutable
capability/request/guard types, a private host repository and the gate authority
core. The ingress proxy retains a reservation through body buffering, upstream
dispatch and response/connection close, with finite limits and no upgrade path.
Public CLI execution, installed listener composition and all lifecycle writer
integrations are not complete. Source checks cover the offline worker, cold topology and in-memory
gate; Linux restore and assembled runtime acceptance remain unverified.

`site_baseline` can be statically parsed, but stack up and host apply refuse
execution with `site_baseline_unsupported` while this integration is incomplete.
An owner-context frame cannot enable it. There is no configuration override.

Legacy controller login/source writer callbacks and declared-baseline exec also
refuse before their effect path. Manifest-dispatched apply, recovery, refresh,
retirement, source sync, login and image operations cannot silently ignore this
declaration. These refusals close specific fallback paths; they do not replace
host-authoritative all-writer admission, recorded-target deletion/heal fencing
or an installed dispatcher. Those integrations remain incomplete.

The repository uses canonical host/target identity, an incarnation namespace,
no-follow descriptors and owner-private files. Baselines publish create-only.
The gate holds exclusive process-lifetime ownership and the publication mutex
through file and directory fsync. It starts denied after every restart. Result
inspection and exact replay report historical outcome with current safety;
neither can release ingress. Engine execution intents record actual exec IDs,
and release requires acknowledged start plus subsequent engine cessation evidence. Prior-process and terminal tokens cannot authorize mutations. Immutable names use atomic no-replace rename. Known partial failure and
uncertainty retain a fence.

Only the eventual authenticated owner control adapter may call mutation methods.
The ingress adapter must mediate the whole forwarded request lifetime and drain admitted traffic before effects; a one-shot auth check cannot supply this barrier; the core
alone does not quarantine a running site. Cold-driver proof, transport and
all writer integrations remain required before this capability can be used.

The owner-bound Engine port uses the explicitly selected Unix socket and a
verified local peer, with the existing engine preflight. Exec creates an Engine
identity before dispatch. An isolated fixed Python trampoline in the trusted
image acknowledges actual process execution and waits for permission before
caller argv; binary stdin starts after its handshake. This requires
/usr/bin/python3 and /usr/bin/timeout in the trusted image. Stream EOF alone is
not cessation: the gate invokes a fresh Engine inspection after acknowledgement.
The port uses Engine API v1.45 and refuses unsupported runtimes; compatibility
and stream/timeout behavior remain unverified. Protocol reference:
https://docs.docker.com/reference/api/engine/version/v1.45/.

Tracked private execution revalidates original authority before GO and during
streaming. Its fixed foreground timeout uses the original monotonic deadline
with KILL and no extra termination grace. Authority loss or closing a possibly
started stream without fresh cessation evidence attempts one bounded kill of
that original container; failed/unknown cleanup never releases the fence. The
normal completion keeps supervision until fresh Engine cessation is acknowledged. Real
controller-loss/clock/kill behavior still requires installed runtime proof;
the persistent listener integration is not supplied by this stream class.

Host target identity comes from the lifetime store's host-assigned incarnation
and capability binding. targets.py owns the separate nonsecret rendered target
record; controller manifest/worktree paths are not host authority. Pending
bootstrap metadata grants no runtime permission. The canonical actor lock spans
all incarnation directories for one physical target. Lifecycle publication and
listener/driver integration remain unfinished.

`wordpress.py` inspects the complete fixed container/volume topology, immutable
image identities, successful exited initializers and all volume users including
containers outside the target. It stops active writers before requiring a clean
database stop, then restarts only the original running set. Each effect requires
held authority. This is lifecycle source, not proof that ingress or archive
execution is installed. Unsupported layouts refuse rather than adapting paths.
Restart waits for the fixed MariaDB `healthcheck.sh --connect
--innodb_initialized` health proof before starting dependent writers or running
WordPress login/guard commands. Only read-only observations repeat, bounded by
the original operation deadline and a 60-second readiness ceiling. Timeout or
unknown health configuration retains the fence; no command replay repairs it.

`worker.py` reads already-open fixed-scope descriptors and writes a bounded
private archive with a complete checksummed inventory. It rejects links and
special files. Restore verifies an anonymous private copy before deletion,
requires Linux O_TMPFILE support, and replaces only database storage,
wp-content and wp-config.php. Full member inventories and payloads are private;
they must never enter public job evidence. Container helper descriptor delivery
and installed login/orchestration/writer-fence integration remain prerequisites.
The worker alone cannot authorize restore.

`operations.py` constructs trusted-owner execution context only inside the
original durable local child, using retained job and process/source evidence.
It rechecks cancellation and a fixed monotonic deadline before effects. The
optional internal `include_deadline` job projection adds no argv or values and
leaves the default delivery projection unchanged. This context is not the
shared-server credential grant and cannot cross a client/socket boundary as
caller-created fields.

`service.py` sequences original-request replay, quarantine/drain, fixed guard,
private current-login preservation, cold stop, archive work, prior-set restart,
login overlay, guard/readiness and atomic result/release. `login_state.py`
retains only recognized generated login code and consumed markers in a private
fsynced bundle; unknown declarations refuse. The isolated storage/real readiness
port must come from trusted installed composition. `storage.py` now supplies a
concrete isolated helper launcher, with fixed named-volume mounts, private
repository descriptor leases, an immutable image and no network. Container
workers are tracked separately from Engine execs until subsequent terminal
inspection with Pid zero. No production
factory or enabled capability is inferred from their existence.

`release.py` consumes an injected genuine installation binding and the exact
root-controlled worker extension. `listeners.py` verifies actual supervisor-held
AF_UNIX listening sockets and current peer identities. `listener_server.py`
serves those inherited sockets with bounded concurrency and one private control
frame per connection. It creates no pathname, discovers no socket and accepts
no mutation over the control protocol. Installation authority is revalidated
while forwarding requests, including before dispatch after body buffering.
These adapters have no installed public factory. Their private authority-status
always reports unavailable until owner dispatch, all writer integration and
runtime acceptance exist; it cannot satisfy Miu ensure/create.

Private gate authority schema 2 retains an independent writer journal as well
as baseline requests. `inspect_exec` uses the original independent request id;
only a nonempty set of acknowledged execs with subsequent terminal Engine
observations can project cessation proven. It never derives cessation from a
baseline result, released generation or empty execution set, and never releases
a failed fence. Retained outcomes survive later writers and gate restart, while
current ingress starts denied. Private schema 1 is refused rather than migrated.
No deployed schema is changed by this source work.

`held_writer.py` proposes the concrete in-process proof type and issuer checks
for credential consumption under a current supervisor writer. Only a private
composition of actual release/ownership/gate objects can issue a scoped proof.
No public factory calls it, and its presence cannot establish accepted admission
or installed capability. The feature 085 held-writer contract (on the
`feat/miu-site-backend` branch) holds the source proposal, including separate
086 admission and SourceAuthority obligations.

`factory.py` composes real installed binding/extensions, immutable worker release,
Engine, current host/lifetime target, canonical owner lease and native owner
replica lock from a genuine original owner job. Ordinary exec records actual
Engine identity/start/cessation under that job's deadline. Credential contexts
nest inside its held proof and final readiness/publication waits for caller
contexts to finish. The owner request type is distinct from baseline requests
and credential receipts. Neither this module nor its presence registers a
capability. Persistent-supervisor dispatch, child admission, completed lease
retirement and the complete registered remote-alias lock set are still needed
before a public backend can use this composition.

`peer_admission.py` now loads original durable child authority from a protected
kernel peer and retained job/process/source/invocation evidence. The registry
exports only an opt-in invocation digest; default projections remain unchanged.
This removes the need to trust a child context frame or deserialize its Python
operation. Command reconstruction/dispatch and public original-exec inspection
are still missing. The present target-specific loader is WordPress-scoped; it
is not a generic Hub target registration or agent run broker.

`adapters.py` shares strict request/refusal behavior between CLI and the opt-in
MCP `hosting_baselines` group. The three named baseline commands parse but
refuse unavailable execution before bootstrap. Default/project MCP catalogs
do not add this group. Registration proves tool ownership only, never installed
baseline capability. The shared factory currently produces only an inert
adapter; it cannot construct a listener, owner context or mutation service.
