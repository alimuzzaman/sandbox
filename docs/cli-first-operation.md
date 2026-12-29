# CLI-first Sandbox operation

Sandbox can be used entirely through `sb`; an MCP server is optional client
integration, not a requirement for local development or remote deployment.

## Durable remote-first execution

Projects can opt into a configured remote default:

```json
{"runtime":{"default":"remote","remote":"scaleway-sandbox","workspace":"default"}}
```

Instance lifecycle is exempt from that inference: `sb ensure`, `sb status`, and
`sb logs` with no selector always act on the LOCAL instance. They go remote only
for an explicit `--remote NAME` or a project whose `runtime.default` is
`remote`. Registering a single remote therefore never moves a plain dev boot
onto a VPS. Durable job execution keeps inferring the one configured remote.

For durable `sb test`, an explicit `--instance NAME` pins the run to that
named local registry instance when `--remote` is not also supplied. This keeps
an instance selector from silently turning a local test request into a source
push to an inferred remote; use `--remote NAME` when the remote target is
intentional.

For a local project outside the current working directory, pass
`--project-dir DIR` to `sb status` or `sb logs`; that root selects the registered
instance by default. `--local` remains accepted as an explicit spelling for
scripts that already use it.

If the instance name is already known, `sb status --instance NAME` and
`sb logs --instance NAME` select it directly from any working directory; the
controller does not consult the current directory as a fallback.

When local `sb status --json` has no registered project context, it emits one
`instance_context_missing` error document and exits 2. Use
`sb instances --json` for the global inventory, or pass `--instance NAME` for a
known instance; it never guesses a default.

When a clean-URL project status is non-ready, the command also performs a
bounded published-listener check. If the proxy endpoint is down, the result
names that condition and points to `./sb domains up` (or the owning service) so
an HTTP hang is not mistaken for a slow WordPress runtime.

`sb ensure` performs a bounded, read-only `docker info` preflight before it
allocates ports or writes `sandbox.local.yml`/the instance registry. If Docker
Desktop/OrbStack is stopped or its socket is unreachable, it fails within a few
seconds with a retry hint instead of waiting for the outer provisioning timeout.
Herd-backed projects skip this Docker check.

Use `--local` as an explicit override. Remote execution deploys the exact local
working tree before acceptance, then the remote supervisor drains process pipes
to durable local files. CLI/MCP callers read bounded retained output by cursor;
they do not hold test pipes open across SSH.

If remote source staging times out before a durable job is accepted, the CLI
returns a typed transport error with `--local` as the safe local fallback; it
does not expose the underlying subprocess command as a traceback.

### Errors

A command that fails unexpectedly exits 1 and never prints a bare Python
traceback. With `--json` it prints one object on stdout:

```json
{"ok": false, "code": "job_not_found", "error": {"code": "job_not_found", "message": "...", "retryable": false}}
```

Without `--json` it prints one `error:` line on stderr. Read `error.code`; the
message names the cause and the next step. Refusals that already had their own
JSON shape keep it.

`internal_error` means Sandbox did not expect the failure. It also has the
exception `type` and `traceback_file`, a file only you can read, so attach that
file to a bug report. It is in `$SANDBOX_HOME/tracebacks`, which keeps the newest
20, or in the system temporary directory when that home does not exist or cannot
be written. `SANDBOX_DEBUG=1` prints the traceback on stderr instead, for every
error that reaches this point. Messages and tracebacks go through the shared
secret redaction. A child command that failed or timed out appears as its program
name and argument count, never with its arguments.

A command that asks for confirmation returns `confirmation_required` when stdin
is closed, and changes nothing. Pass `--yes`.

For an opt-in disposable source relationship, use `sb sync` with explicit
`--project-dir`, `--remote`, and `--workspace-id` selectors. `live` accepts
non-blocking event signals, `checkpoint` sends only `sync once --checkpoint`,
and `off` keeps ordinary edits and commits local. `sync stop` preserves pending
state; `sync resolve --confirm` clears only a recorded divergence gate.

Once a remote job is running on its selected VPS, Sandbox invokes its nested
project commands with `--local`. In that context, `--local` means the selected
VPS's co-located runtime, not the developer workstation; it prevents a
remote-first project policy from recursively submitting another remote job.
The internal `--in-instance` mode then runs the explicit command directly in
the declared Compose service, preserving the project's pinned container image.

```sh
./sb exec --remote scaleway-sandbox --workspace node-unit --timeout 3600 --detach \
  --request-id node-unit-tests-1 -- npm test
./sb job-status <job-id> --json
./sb job-output <job-id> --follow
./sb job-output <job-id> --stream stderr --tail-bytes 8192 --wait-seconds 2
./sb workspace create --local --workspace node-unit
./sb test matrix --local --workspace node-20 --workspace node-22 --timeout 3600 -- npm test
./sb ci run .github/workflows/tests.yml --remote scaleway-sandbox --timeout 3600 --json
```

The optional test mode may be omitted when forwarding a child command; keep the
`--` delimiter so the first child flag is not interpreted as the mode:
`./sb test --project-dir <dir> -- --testsuite unit`.

Use a named persistent workspace for development. Use deterministic isolated
labels for parallel matrix cells, retain failures for diagnosis, and reset or
destroy workspaces explicitly. For live remote operations, prefer the
co-located remote MCP server and its durable job status/output tools.

Generic Compose instances are resource-bounded by default (2 CPUs, 4 GiB RAM,
and 512 PIDs); override those values only through `compose.resources` in the
project descriptor. The remote scheduler admits at most two jobs and refuses
new work below its free-memory/disk floors. Use the authenticated, log-free
control-plane host snapshot:

```sh
./sb remote service diagnostics scaleway-sandbox --json
# opt-in service-backed process/app view plus optional non-sudo Docker stats
./sb remote service diagnostics scaleway-sandbox --processes --json
```

The process view uses only PID, sanitized process name, CPU percentage, and RSS,
and `comm`; it never reads command lines, arguments, environments, working
directories, Docker inspect/top, or sudo. Names and row counts are bounded and
unsafe/path-like names are redacted. CPU is the lifetime average reported by
`ps`, not an instantaneous sample. RSS may double-count shared memory, the
snapshot can drift immediately, and Docker rows overlap host processes and are
therefore never added to process totals. Grouping by `comm` is heuristic and
group CPU can exceed 100% on multicore hosts. Docker memory parsing supports only B,
KiB, MiB, GiB, and TiB. The process response requires diagnostics schema 2 and
`transport: control`; update an older installed remote through the supported Sandbox
lifecycle first. The deprecated `--ssh` flag is rejected before remote lookup.

Output observation is control-plane only: `job-output` reads durable files in
bounded cursor pages, including a selected stream, a tail, or a bounded
long-poll. It never keeps the test process's stdout/stderr pipes open over SSH
or MCP. MCP `run_tests(..., remote=..., workspace=..., timeout_seconds=...)`
uses the same detached runtime and returns a job ID; use `job_status` and
`job_output` to observe it.

`ci run --remote` applies the same durable model to compatible Linux workflows:
preflight first, deploy once, then submit an aggregate parent and isolated child
job for every selected workflow matrix cell. The parent status includes child
counts while each child retains its own output, deadline, workspace, result, and
artifact declarations. Use `--local` to force the local `act` path.

Start in any configured project with:

```bash
./sb guide --project-dir .
./sb skill show sandbox-cli
```

The guide detects the runtime and emits only its useful commands.

## Disposable review worktrees

Project discovery is intentionally restricted to `$HOME` and configured
`SANDBOX_PROJECT_ROOTS`. Keep temporary review worktrees under an allowed root,
not the system temporary directory:

```bash
review_root="$HOME/Sites/sandbox-reviews"
mkdir -p "$review_root"
export SANDBOX_PROJECT_ROOTS="$review_root"
git worktree add --detach "$review_root/pr-123" origin/feature/pr-123
./sb ensure --project-dir "$review_root/pr-123" --label pr-123 --create --local
```

This keeps project discovery and instance ownership inside the explicit
allowlist. No system-temp exception is inferred.

## Generic Compose

```bash
./sb init --type compose
./sb ensure
./sb status
./sb status --instance <name> --stats --json
./sb status --remote <remote> --instance <remote-instance> --json
./sb logs
./sb exec -- sh -lc 'npm test'
./sb deploy --remote <name> --ensure --expose
```

`./sb doctor --json --report-only` is an opt-in automation mode for a completed
audit with failed checks: the JSON keeps `ok: false` and `exit_code: 1`, while the
process exits 0 so callers can consume findings. Preflight or transport failures
still exit non-zero. Without `--report-only`, doctor keeps its normal failure exit.

`sb logs` returns a bounded 200-line snapshot by default. Use `--lines` (or
`--tail`) and `--since` to narrow it, or opt into streaming with `--follow`.
The same controls are forwarded for explicit remote lifecycle observations.

`sb exec` accepts an explicit argv list and runs it in the configured public
Compose service. It does not invent a shell, service, or package command.
Use `--project-dir DIR` when invoking from another checkout or shell; Sandbox
resolves the registered instance owned by that project instead of consulting
the caller's current directory:

```bash
./sb exec --project-dir <dir> -- sh -lc 'npm test'
```

`status --stats` is an opt-in, bounded local Docker snapshot for the selected
instance. It reports per-container CPU percentage, memory used and percentage,
and PID count. The snapshot can drift immediately, and a zero-CPU sample does
not prove that an instance is unused or safe to stop. Docker timeouts or
unavailability are represented by a typed, non-fatal `container_resources`
result. For remote hosts use `remote service diagnostics --processes`.
When the remote instance name is already known, the remote `status`/`logs`
forms above target that inner instance directly and do not require a local
checkout or prepared workspace.
When a project-root remote status has no registered instance, `--json` returns
`status: "unavailable"` with `error.code: "remote_instance_unavailable"` and a
`feasibility` object (`read_only: true`, `mutation_required: true`). This is a
read-only observation; it never creates an instance or treats the missing
record as a successful/empty status.
For durable submissions, pass a stable `--request-id` so an uncertain caller
can replay the same request without creating a duplicate. A request ID cannot
turn a direct local or internal `--in-instance` invocation into a durable job;
those calls fail with `--request-id requires durable execution; add --detach or
select --local/--remote`.

## WordPress

```bash
./sb init
./sb ensure
./sb status
./sb wp --timeout 60 -- plugin list
./sb wp --project-dir <dir> --timeout 60 -- plugin list
./sb wp --remote <name> --project-dir <dir> --timeout 60 -- plugin list
./sb test
./sb test unit --project-dir <dir> --label <label> --remote <name> --timeout 500 -- --filter Smoke
./sb deploy --remote <name> --ensure --expose
```

WordPress-only commands remain capability-gated and are not valid for generic
Compose projects.

For Docker-backed instances, supported local plugin/theme ZIPs, media files,
and `eval-file` scripts are staged through Sandbox's download-cache mount before
WP-CLI runs. Temporary staged files are removed after completion or timeout;
Herd continues to use host paths directly. Paths must resolve to regular files
no larger than 512 MiB.

`sb wp --local` is accepted as an explicit local-runtime selector for scripts
that share target flags across Sandbox commands; `--project-dir DIR` selects
the registered instance for that project from any working directory. Neither
flag changes the WordPress command payload.

Synchronous `sb wp` waits up to 60 seconds by default. Pass an integer from 1
through 3600 with `--timeout` before the `--` delimiter to change that bound:
`./sb wp --timeout 120 -- plugin list`. The Compose client wait is a caller
bound only; it does not guarantee that the container process terminated. A
timeout therefore reports completion as unknown—inspect state before retrying,
or use `--async` for long work. Sandbox never retries a timed-out command
automatically, and synchronous WP stdout remains raw rather than wrapped in
JSON.

After `sb deploy --remote NAME --ensure --expose`, `sb wp --remote NAME`
targets that exact deployed project and label through authenticated control
HTTP. The controller requires matching runtime-revision and service-ownership
evidence, then invokes only the co-located `sb wp --local` boundary. It does
not stage source, create a job workspace, route through generic `sb exec`, fall
back to SSH, or retry an unknown result. Generic Compose projects are refused
before dispatch.
The controller also requires the request revision, service-unit receipt, and
digest of its live staged source to match, then revalidates the stable identity
of a non-symlink deploy path immediately before launch. Stdout and stderr are
drained concurrently into fixed-size edge buffers. Bounded termination on
timeout or output overflow is limited to the owned process group and returns a
nonzero unknown result.
Remote `plugin install`, `theme install`, `media import`, and `eval-file` are
refused because their local forms can stage host-file operands. Leading WP-CLI
global options do not change this. Use a
non-staging WP command or a separately reviewed artifact workflow.

`wp post list` does not support a `--search` query argument: WP-CLI forwards
that unknown spelling to `WP_Query`, which can silently return an unfiltered
list. Sandbox rejects it before execution so a list cannot accidentally feed a
destructive cleanup loop. Use the supported `--s=<term>` query var, or inspect
and validate explicit IDs before updating or deleting posts.

`./sb test` consumes its Sandbox routing options whether they appear before or
after the mode. Keep PHPUnit arguments after the `--` delimiter; only those
tokens are forwarded to the runner, including a focused file such as
`./sb test unit -- tests/Unit/SmokeTest.php`.

When a ready instance's containers are stopped, `sb ensure` reports
`instance_runtime_stopped` instead of presenting it as missing mount evidence;
start the unchanged stack with `sb up --instance NAME`, then retry ensure.

`./sb ensure --json` redacts every credential-shaped field, so `login_url`
arrives as `?sandbox_autologin=[REDACTED]`. A local test harness that needs a
password-free admin session passes `--reveal-login`: it restores `login_url`
alone and leaves the other credentials redacted. A local record must prove its
host is loopback-bound; a remote ensure record is revealed on the flag alone,
and the flag is forwarded to the VPS so its own redaction does not strip the
token first. A remote staged from a runtime that predates the flag ensures
without it and reports that — restage with `./sb remote provision <name>`.
Treat a revealed URL from a publicly exposed instance as an admin credential:
write it to a gitignored descriptor, never to a log or a commit.

Remote `ensure` fails closed when SSH exits successfully but returns no JSON
document. It emits `error.code=remote_empty_output`; inspect remote state before
retrying. SSH-level failures (exit 255) now report `remote_authentication_failed`,
`remote_unreachable`, or `remote_connection_lost`.

If the remote child exits nonzero, Sandbox still parses its single bounded JSON
stdout document first. The typed child code/message and exit code remain the
failure; bounded redacted warning stderr is secondary `transport.stderr` only.
Malformed, multiple, or oversized JSON is rejected with a typed transport
failure; `NaN` and infinite constants are invalid. The SSH client concurrently
drains each stream into its own cap. A local timeout or either stream crossing
the cap terminates the client and reports completion as unknown rather than
parsing retained partial output. Raw tracebacks are not forwarded. This is
locally regression tested; it does not prove any installed remote revision or
live failure path.

When `login_url` contains a `sandbox_autologin` query parameter, the JSON also
includes the derived boolean `login_url_redacted`. It is `true` whenever the
placeholder remains, the URL is unusable or non-loopback for a local reveal,
the input was already redacted, or the reveal fails. It is `false` only after a
successful explicit `--reveal-login`; callers must not use a producer-supplied
status field as proof that a token was revealed. Remote-list reachability is a
separate read-only SSH probe: it runs exactly one non-multiplexed `ssh ... true`
with a ten-second bound and never falls back to the stateful SSH transport.

## MCP

Run `./sb mcp --project-dir .` only when an MCP-capable client needs live tool
calls. Its catalog remains scoped to the detected runtime.
