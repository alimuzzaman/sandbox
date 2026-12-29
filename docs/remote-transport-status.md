# Remote transport status

The control-plane migration is staged. Normal host diagnostics, resource probes,
resource cleanup/revalidation, and dashboard inventory use the authenticated remote
service. They fail closed when the service is unavailable; they do not fall back to
SSH.

Control HTTP requests go directly to the selected endpoint. Ambient HTTP proxies
and redirects are disabled, including for the primary request and legacy bearer
HTTPS requests. Redirect responses remain HTTP errors; neither a credential nor
a mutation body follows them. Explicitly proxy-routed requests refuse before a
connection. Joined/Tailscale registrations never retry a recorded public origin
after DNS failure. Legacy owner HTTPS registrations retain the existing recorded
origin fallback with TLS hostname verification and no proxy or redirect.

| Surface | Current transport | Boundary |
| --- | --- | --- |
| `remote service diagnostics`, process/container view | authenticated service | migrated |
| `remote resources` observe/reclaim/lease/revalidate/remove | authenticated service | migrated |
| `./sb web` remote inventory and bounded deep refresh | local loopback BFF → authenticated service | migrated |
| `remote ssh` | explicit operator CLI command | escape hatch only; never internal/MCP |
| `remote join`, `remote service refresh` | authenticated service identity discovery | local registration only; no service changes |
| provision, service install/migrate/stop/status, recovery | SSH lifecycle | retained recovery/bootstrap exception |
| source upload, plugin mirror, bulk staging | tar/rsync/SSH | retained staging exception |
| jobs, workspace control, ensure/status/logs | SSH controller today | next migration slice |
| domains, Docker-pool control, deploy/hosting/preview | mixed SSH and local control | next migration slice |
| Hermes and recovery inventory | SSH-backed adapters | next migration slice; recovery remains an exception |

“Migrated” means the normal code path is typed, authenticated, bounded, and service
backed. It does not mean that SSH has been removed from lifecycle or source-transfer
recovery paths. The operator command is deliberately explicit:

Joining records the admitted service's ownership marker, runtime revision and
canonical machine identity from the existing schema-1 host-memory status contract.
Ordinary access automatically repairs missing metadata on an existing joined
controller through the authenticated service, within the caller's budget. No
per-controller permission or credential approval is required. An optional explicit
metadata refresh remains available:

```sh
./sb remote service refresh NAME --json
```

This writes only the local registration. It uses tailnet admission without an
owner bearer token or SSH, validates the complete response, preserves existing
pins and unrelated registration fields, and refuses identity/revision drift or a
concurrent registration change. It does not upgrade the remote, repair SSH, change
stack reservations, or bypass runtime compatibility admission. If the service
revision changed, use the separately reviewed lifecycle path; refresh cannot
replace a pin. A successful join does not imply every SSH operation is available.
After an authorized service update, a controller containing the compatible-cache
adoption option can reconnect the existing registration with:

```sh
./sb remote service refresh NAME --adopt-compatible-revision --json
```

This explicit version transition validates the full authenticated response, the
same saved machine/ownership marker and the actual selected unit's compatible
protocol/revision verdict before CAS-changing only the observed revision cache.
It never changes PinStore bindings, strict-mode pins, old operation adapters,
plans, stack reservations or delivery evidence. Strict or unproven compatibility
refuses. Older controllers must receive the reviewed client update to gain this
option; removing/rejoining is unnecessary. Normal refresh and operation-bound
revision checks remain strict, so old plans are not revived by this command.

Installer rollback keeps its private source/unit/environment recovery material
when restoration is incomplete. Source exchange reports its mode before the
post-exchange durability check so a failed fsync can still restore the exact
prior source. Missing activation outcome or failed restoration returns
`remote_service_rollback_indeterminate`, stops the selected Sandbox service and
withholds restart. Inspect that original attempt before another migration.
Credential preservation requires a current unit revision and a private,
nonsymlink credential file. Unsafe credential metadata or symlinked source paths
refuse before exchange, without requesting a local token or input.
Ordinary host-memory status and authenticated target-identity lookup also enforce
the saved machine pin; a changed machine or malformed pin refuses without refresh.
Legacy owner registrations with no machine pin keep their existing behavior.

An existing owner's registration that still selects public SSH can explicitly
move the same named record to keyless Tailnet transport:

```sh
./sb remote service refresh NAME --tailnet-only --adopt-compatible-revision --json
```

This requires the saved service marker/revision and a saved machine identity,
either the control pin or a prior confirmed host-identity pin. It first verifies
tokenless HTTP control, keyless SSH to the saved numeric Tailnet address, matching
machine identities, the observed existing front door and the selected compatible
owner unit. Only then does one local registration CAS change the connection.
It preserves the Linux account, unrelated metadata, credentials and operation
pins, and never changes the server, SSH policy, ingress or another controller.
The transient proof record contains no bearer. Joined Tailnet HTTP explicitly
uses no Authorization header even if a stored legacy bearer remains, and its
SSH unit probe skips credential-file authentication. Admission is proved by the
separate tokenless control request. Legacy nonjoined bearer paths are unchanged.
This transition supports the existing nginx profile or an unassigned profile
whose front door can be observed; explicit Caddy pins remain unsupported here.
Malformed/conflicting pins, strict revision drift or unproven observations refuse.
The option does not apply to `remote add` or other remote actions.

After adoption, doctor uses the same tokenless header selection. The shared
HTTP opener requires the saved numeric Tailnet address and refuses bearer
headers, proxies, redirects and public endpoints. Joined SSH refuses a changed
transport rather than returning to ordinary SSH. `remote up` and
`remote service migrate` preserve the remote owner credential file even when a
legacy bearer remains stored locally. The shared installer enforces that rule
for low-level callers too. `remote provision --force` cannot replace a joined
Tailnet registration; use the supported lifecycle commands instead.

Control protocol 28 adds `sb host share create|list|revoke --here` (contract
`host.share-here.v1`, `sandbox/hosting/server_share.py`), listed under
`host_share_capabilities` in `job-capabilities`. A joined controller reads that key first
and refuses a runtime without it. For `create` it sends only its token's SHA-256 (with
`--agent-link` when the link must go to `--json`); the installed owner answers with one
JSON line carrying the contract, `target_identity`, `ownership_marker`, the echoed
`token_sha256`, `link_id`, `hostname`, `agent_mint` and the expiry, never a link. 28
serves every runtime 27 did.

Control protocol 29 adds optional keys only (decision
`docs/decisions/0003-protocol-29-refusal-reasons.md`). A server exec refusal from
`job-start` or `job-capabilities --inspect-host-target` may carry `reason`, one closed
cause such as `compose_file_drift`, and for a project file a project-relative `locator`;
`sb host exec` shows both and a matching hint. The workspace busy refusal's `detail`
carries `busy_cause` and `holder_job_id`, and `sb workspace --json` reports
`retryable`, `timeout_seconds` and `hint` on `workspace_remote_timeout`. A v28
controller ignores the new keys; a v29 controller reading a v28 server sees none and
keeps the generic hint. 29 serves every runtime 28 did.

Control protocol 27 records the `_helper_failure` detail keys of the PostgreSQL
recovery transport (`helper_code`, `step`, `command`, `exit`, `check`), which ee78ede and
0a79b72 added under 26 without a bump. The controller builds them from the helper's
final stderr line; an older helper emits no such line and an older controller ignores
it, so 27 still serves every runtime 26 did (`CONTROL_PROTOCOL_OLDEST_SERVED` unchanged).

Control protocol 26 adds `sb host login-url --here` (contract
`host.login-url-here.v1`, `sandbox/hosting/server_login_url.py`). The installed
runtime lists the contract under `host_login_url_capabilities` in `job-capabilities`
(a key of its own: `capabilities` admits only contracts every controller knows). A
joined controller reads that first and refuses a runtime without it, then sends only
its token's SHA-256 to the installed owner. The owner installs the hash for a stack
it records and answers with one JSON line: `login_base` (the link without its
`#token`), `token_sha256`, the contract, `target_identity` and `ownership_marker`.
The controller shows the link only when those match its request and registration.

The protocol 26 shape file also records payload keys that earlier merges changed
under 25 without a bump: `server_cli_apply_capabilities` and
`source_repair_capabilities` in server-CLI capabilities,
`recover_server_cli_exec_acceptance`, `job_policy` and `parent_job_id`. Read 26 as
covering those too, not as a login-url change only.

Control protocol 25 adds optional `tailscale_host` to receiver-owned server-CLI
routing metadata and its retained provenance. It is emitted only for a unique
Tailnet IPv4 address observed on the local `tailscale0` interface. Public
`origin_ipv4` and `origin_ipv6` still require unique global interface addresses;
they are never inferred from the Tailnet address. Missing or ambiguous Tailnet
evidence omits that field. Historical retained metadata without it stays valid.
Deploy matching source before relying on the new routing field. Older clients
with strict routing-field validation may refuse responses containing the new
field and must update before using server-CLI submission on this runtime.

A connection change does not rewrite historical delivery bindings. If older
target operations require a rebind, first inspect the supported
`remote rebind-host NAME --json` plan; that command must prove the existing target
records and current service identify the same machine before confirmation.
The confirmed write also compares the registration observed before the machine
probe, so concurrent registration changes refuse. Rebinding changes only the
connection acceptance metadata, preserving the original registered digest and
historical delivery receipts.
Do not remove/rejoin the record or edit its state to bypass a refusal.
Pinned history and apply first validate the live machine with the existing status
contract, using the same total operation budget. A foreign apply-plan target
refuses before any request. Exhausted or unavailable identity evidence never
dispatches the requested history or mutation. Refresh also refuses a malformed
existing pin instead of silently normalizing it.

Service status reports live HTTP admission as `control_admission` and uses that
evidence for `authenticated`: true when admitted, false for an observed HTTP
401/403, and null when unavailable. `ssh_access` separately reports the selected
Linux account's SSH path. Missing unit metadata can leave ownership, bind, port,
and service name unknown; it does not establish denied Tailnet access.
Runtime compatibility is independently derived from the
actual selected SSH user's service-unit revision and protocol declaration.
Compatible protocol evidence can admit a differing controller hash; missing,
malformed or incompatible unit evidence cannot. A separate Linux user's empty
home is still a different SSH execution context. This does not repair that home
or establish that every Linux user sees the owner's state.

Joined registrations historically omitted the host front-door profile and therefore
defaulted to Caddy. Ordinary access now adopts a missing profile only after
read-only SSH proves the same machine and uniquely observed nginx or Sandbox
Caddy listener ownership. Unavailable evidence leaves the profile unavailable;
routing refuses instead of assuming Caddy. Explicit nginx adoption is also
available with `remote join NAME USER@HOST --front-door nginx` or
`remote service refresh NAME --front-door nginx --json` for an existing join.
This optional profile step uses bounded read-only SSH probes, checks the same
canonical machine identity as the authenticated control service, and requires
active valid nginx with its conf.d include and no active Caddy. It changes no
host configuration and cannot replace an explicit different profile. Plain
refresh continues to use HTTP only. Existing failed/reserved stack manifests and
delivery requests are not rewritten or retried by adoption. Do not use `remote add`
to repair a join: it changes provisioning metadata.

For joined Tailnet registrations, SSH, SCP and Git use the recorded private Tailnet
address and selected Linux account (for xSpeed, `alim`). They exclude local SSH
configuration, keys, agent and proxies, so they cannot fall back to public or
key-based SSH. The short commands of one `sb` process share one connection, which
no other process can find. It closes when the process exits (after a kill, once it
has been idle for 40 seconds) and takes no new command after two minutes. A login
from before a Tailnet switch is therefore never used by a later `sb` command. Long
streams, and commands for which the connection cannot be prepared, connect on their
own.

Reading a job (`job-status`, `job-output`, `job-list`, `job-metrics` and the artifact reads)
asks the control service first, which needs no SSH login. The answer counts only when it
names the recorded account, service and machine. Otherwise, or when the server is older
than this route or does not answer in time (3 seconds, plus the wait `job-output` asked
for), the same command runs over SSH.

HTTP control admission and Tailscale SSH policy remain separate prerequisites.
An actual SSH policy denial is reported separately; timeout or missing profile
facts are unavailable evidence. Owner registrations with Tailnet HTTP control
keep their separate SSH transport; HTTP configuration alone does not enable
Tailscale SSH on another server. Connection sharing is disabled before launching a command when the
UNIX socket path, including OpenSSH's temporary suffix, cannot fit; no command is
retried and no socket is moved to a shared directory.

Hermes repository authentication and interactive chat use the same joined SSH
policy, including TTY handling and credential input through stdin. Runtime source
upload, provisioning, service start/migration and broker cleanup retain the full
registration through the shared transport. Pro-plugin rsync derives its destination
operand and SSH command from the same resolved endpoint. These changes preserve
existing nonjoined owner SSH behavior; they do not remove the separate lifecycle
credential or normal host/CI secret-preflight prerequisites.

Every direct `remote ssh` command requires `--confirm`, including read-only commands,
and a short `--reason`.

```sh
./sb remote ssh <remote> --confirm --reason "diagnose service" --command 'systemctl --user status sandbox-remote-mcp'
```

Do not use that command as an automatic retry or to bypass a service revision mismatch.

## Joined hosting command results

### Original host-exec recovery

`host exec` uses one absolute effect deadline, including owner/target admission
and fresh target checks through cleanup. Its default is 300 seconds. A shorter
explicit deadline can expire during these checks even for a short child command.
Private capture cannot be published after cancellation, deadline expiry, changed
ownership or uncertain cleanup. `server_cli_exec_observation_unavailable` is not
permission to replay. Read the original job and retained output first. Missing
capture does not prove the child never ran, and recovery cannot recreate its bytes.

When `host exec` loses its submission receipt, for example because the SSH
session died while the Mac slept, the client reads the server's job ledger once
before reporting, within 15 seconds: `job-list --kind server-cli`, then
`job-status` of the matching job. If exactly one server-cli job carries this
request ID and its retained provenance and source equal what this client sent,
the client reads the job's result as usual; if that read fails, it reports
`acceptance: accepted` with the `job_id` and the commands that read it. No match, more than one match, a different request or
a failed lookup stays `server_cli_exec_acceptance_unknown`. The message says which of
these it was, and `cause` says how the receipt was lost (`submit_timeout`,
`connection_lost`, `receiver_failed`, `reply_unreadable` or `reply_mismatch`). The lookup never
submits again and never falls back to the controller.

On an installed revision containing exact-job recovery, plan only this original
server host-exec lease with:

```
sb job-reconcile --remote NAME --job-id ORIGINAL_JOB --json
sb job-reconcile --remote NAME --job-id ORIGINAL_JOB --confirm --expected-plan PLAN_DIGEST --json
```

The second command requires the exact digest returned by the first. The exact-job
path opens only an existing current-schema job repository, read-only for planning,
without migrations, startup reconciliation or a close-time checkpoint. It dispatches
before CLI config/migration/generated-file work on both controller and receiver. This path
rejects explicitly empty job IDs or plan digests before transport/repository access.
Omitted scoped options alone select ordinary global reconciliation. This path
does not run global reconciliation, drain queues, signal processes, replay a job,
rewrite its terminal result or remove workspace/source fences. It requires the
original terminal server-exec row, its durable stopped-work proof, the same boot,
fresh absence of the original process group and every recorded PID, the current
canonical machine/service owner, and the unchanged public target incarnation.
Reused PIDs, missing/denied evidence, other active jobs, a foreign lease, target
drift or changed plan refuse. The original lease holder must match the retained
job, its acquisition time must fall within that job, and its file identity and
content digest must still match under the native target and physical lease locks.
Only that lease is retired after repeated cessation proof; its token is never
returned. An exec whose command reached its own `--timeout` ends `failed` and carries
the stopped-work proof when nothing it started still runs
([remote-job-runtime.md](remote-job-runtime.md)), so this path accepts it; a later
server-owner `host exec` on the target usually takes that lease over first
([remote-hosting.md](remote-hosting.md#host_apply_lease_held)). Intent and completion are appended to the original job's events. An
already absent lease is reported without mutation. An uncertain confirmation
must be followed by a new plan for the same original job, never manual deletion.

An installed source/runtime revision change is allowed between the original job
and recovery, while machine/service pins and all public incarnation fields must
remain identical. A recovery plan is bound to the current installed revision.
Historical timeout records are preserved. New parent-deadline cancellation can
transition to `timed_out`, with cessation evidence recorded after owned work stops.

On a joined Tailscale registration, `host plan`, `host status`, server-recorded `host diagnose`,
`host stack up --plan|--confirm`, the other mutating remote `host stack` actions,
`host recover`, `host retire-delivery`, `host refresh-front-door` and `host destroy`
use the installed retained server CLI.
`host stack list` and `host status --all` are the exception: they read the
remote lifetime store directly and read-only, start no durable job and return
no job receipt. `host stack ttl` and `host stack limits --confirm` are one
write to that store: they also run on the controller, from any directory, with
the owner label from the local `git config user.name` (or `--owner`), and
return their result directly. Their rows report `commit_source: "claim"` (the commit recorded
in the lifetime claim) and `last_apply_source: "unavailable_joined"` (no
controller-local apply record exists for a joined remote).
On the host itself, `host stack list --here` reads that store and the host's own apply
records, also without a job.
Their existing plan/confirmation requirements still apply in the receiver.

`host status --remote R --name STACK` and `host diagnose --remote R --name STACK`
use the server's stack record and rendered manifest. They run from any directory
without uploading caller files or sharing a source workspace. With `--target
PROJECT/ENVIRONMENT`, the same server-record route applies when the current
directory has no hosting manifest and no source is explicitly selected. A local
manifest with `--target`, an explicit `--project-dir`, or an environment-only
selection keeps the command's checkout-based behavior. If a server record is
missing, check `sb host stack list --remote R --json` or the original apply job
named in the refusal. For a missing rendered worktree, the refusal gives the
read-only `host stack repair-source` plan command.

Other commands the server answers from its own records also run outside a Git checkout:
`host tailnet-name --server-held`, `host destroy`, `host stack down|sweep|reap`, and
`host plan|refresh-front-door|retire-delivery` with `--name`, or with `--target`
in a folder that has no `sandbox.hosting.yml`. There nothing is uploaded:
the job runs in the server's own `$SANDBOX_HOME/runtime/hosting/here`, and any number
of them run at the same time. Inside a checkout they upload it, and one server job at a
time can use that copy: a second command is refused with `workspace_busy`, "Not
submitted" and the id of the job to wait for. `host apply`, `host recover`, `host stack up` and
any command given `--project-dir`, `--template`, `--checkout` or only `--environment`
need the project's checkout. `host stack sweep` needs `--owner NAME`: the server does
not know your git name. The command says so and shows your name, but never sends it for
you. When a step before the job fails, the "Not submitted" line names it: the source
upload, the copy into the job's folder, or the server's `runtime/hosting/here` folder.
`host status --remote R` with no target, in a folder with no
`sandbox.hosting.yml`, is `host status --all`, inside a checkout too.
`host plan --name STACK` resolves the server's recorded rendered manifest.
`host status --name`, server-recorded `host diagnose`, `host plan --name`, and
`host tailnet-name list --server-held` wait up to 480 seconds and print the answer.
With `--json`, the answer is one document that includes `job_id`. They exit 0 with
the answer, 1 on failure, and 75 when the job is still running (run the printed
`resume_cmd`). Other retained commands return the original durable acceptance receipt
by default.

The server keeps a workspace record for each command that ran without a source. It is
removed with the job's logs, 7 days after the job ended, and never while the job or a
retry of it is active.
Pass a stable `--request-id`, retain `job_id`, and inspect it with
`job-status JOB --remote NAME --json` and bounded
`job-output JOB --remote NAME --stream stdout --json` pages. Concatenate each
page's `data` using its opaque `cursor` until `has_more` is false after terminal
status. With `--json`, these host handlers emit their command envelope as one
JSON line. A successful outer stack-up job only establishes submission of its
application child; inspect that original child's retained result separately.
Unknown acceptance or missing output never authorizes a second submission.

These routes select server credentials before controller provider preflight.
Explicit controller credential options refuse on these joined routes.

`host tailnet-name add|list|renew|remove` is excluded from this owner dispatcher.
Its controller retains DNS, ACME and broker authority; its existing fixed remote
runner uses the registered transport. Tailnet transport authentication does not
move provider credentials or controller-owned records onto the server. Lower-level
support for a genuine retained owner target does not mean the ordinary command
selects it. This remains a distinct full-goal authority/coverage gap, not proof
that tailnet-name works from a credential-free laptop.

Exact delivery reads and rendered-source repair now have separate fixed paths in
source. `delivery inspect --server-owned --remote NAME` requires one named target
or original admitted job and one exact operation/request selector. It returns a
bounded recorded summary synchronously. `host stack repair-source` uses explicit
plan/confirm and an exact plan digest. Neither path stages caller source or submits
a durable job. See [server-owned delivery inspection](server-owned-delivery-inspection.md)
and [rendered checkout lifetime](rendered-checkout-lifetime.md). These are candidate
source changes, not installed capability or runtime acceptance evidence.

Delivery exposure attempts also recognize this genuine current owner target for
machine identity and require the same retained remote alias. Other callers keep
the existing authenticated remote identity lookup. A metadata dictionary cannot
select owner execution or bypass that lookup.

Image settlement signing is separate release approval authority. `host image
settle --remote NAME --settlement-phase sign-approval|sign-forward-approval`
requires its configured approval public key and SSH signing agent. Those keys
are not transport login credentials. `install-approval` and
`install-forward-approval` consume existing signed artifacts instead; all
signature and target checks remain required. This does not promise that every
remote-targeted operation needs no additional authority.

## Joined preview receiver contract

The preview-owned preconfiguration hook consumes the real forwarded CLI argv and
routes create/list/destroy/cleanup through a retained server CLI job. Its receiver
must advertise `preview.owner-cli.v1` (actual preview grammar plus conditional
delete options). This is an additional capability requirement within protocol 25;
the transport implementation and image approval-signing authority are unchanged.
A receiver upgrade and runtime acceptance are still required before relying on it.
Caddy create uses the genuine owner's existing `deploy-src/hosts/preview-*`
publication boundary, original staged root/commit, source lease and exposure
request/receipt fences. Server inventory and Cloudflare stay with that owner.
Nginx create remains unsupported and is a capability refusal, not a Tailnet
transport failure. List and custody-checked destruction are still server-routed.
No new nginx routing, controller token forwarding, server alias registration or
self-SSH path is provided. No live provider, instance or frontend was exercised.
