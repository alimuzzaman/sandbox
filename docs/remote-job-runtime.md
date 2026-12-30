# Durable remote job operations

Remote test and CI jobs are detached before the control connection returns. The
supervisor is the only process that reads the child stdout/stderr pipes; it writes
stdout, stderr, combined event order, metrics, and terminal integrity metadata to
the job store. SSH and MCP retrieve bounded retained pages and never own the
child pipes.

Joined capability discovery recognizes the installed `preview.owner-cli.v1`
component alongside the fixed job and stack-reference contracts. This is component
metadata, not an owner-role grant; machine, marker and runtime pins still match
before local metadata adoption. `job-capabilities --name` is an installed host-target
selector, not remote selection. Invoke that metadata command on the selected server
through the supported registered `remote ssh` command when diagnosing discovery.

## Files a job makes are not kept

A new job in the same workspace replaces all files there with your current source. Files
that an earlier job made are deleted, reports and build results too. This is by design
([0017](decisions/0017-staged-job-source.md)). To keep them:

- `sb run --get PATH` runs the command and copies the files back.
- A step in a test plan can name them as `artifacts`; fetch them with `sb job-artifact-get`.
- Start the next job with another `--workspace` name.

## Source checkout shape

Remote exec, test and job submissions push the project's committed `HEAD` plus a
snapshot of uncommitted files. A named branch is pushed under its own name. A
detached `HEAD` (the usual `git worktree add --detach` PR-review checkout) is
pushed to an immutable `sandbox-source-<sha>` ref, so no branch has to be
checked out. A project directory that is not a git checkout with a commit is
refused with `source_not_git_checkout` before anything is sent, also by
`sb ci preflight --remote`. Use `--local`, or
`sb run --remote NAME --project-dir DIR -- COMMAND`, which sends the current files
without Git and runs the command in a container. For a command that needs no
project files, use `--no-source` (next section).

`--source-commit` and `--source-ref` need a checkout without uncommitted changes.
The refusal names up to five changed files. Drop the option to send the current
files, or commit them.

The push limit follows `--timeout`, from 120 to 3600 seconds. A push that reaches it
fails with `remote_push_timeout`, which names the limit and what Git had sent. No job
is accepted then.

On a joined remote that names `job.staged-source.v1`, a single job (`job-start`, `exec`,
`test`) does not use the shared checkout below. The commit is pushed to a ref of that start,
`refs/sandbox/start/<time>-<random>`, and one command on the remote builds the workspace from
it and the uncommitted files, measures it and puts it in place. Starts of one project do not
wait for each other or see each other's files. Files that Git ignores and that somebody put in
the shared checkout (`sb deploy --include`) are not in the workspace. If a start
is killed while it replaces a workspace, no job is accepted there until the next start in that
workspace has replaced it completely. Until then the old files are in
`deploy-src/.<workspace>.backup-*`. The newest 20
commits stay under `refs/sandbox/base/`, so later pushes stay small. `job-matrix`,
`sb ci run`, `sb e2e`, `sb host` and older remotes use the shared checkout.

Receivers supporting `job.source-content.v1` measure the deployed working-tree
bytes, executable modes, symlink targets and detached Git HEAD under the source
lease. Git pushes update objects/refs only; they cannot publish working-tree
files through `receive.denyCurrentBranch=updateInstead`. The measured content
digest travels separately from the existing source identity and dirty digest.
Workspace copying checks both the source and the staged copy against it. New
admission rechecks the actual workspace while holding the same checkout lock
used by refresh, through the SQLite acceptance commit. A changed tree is refused
before acceptance, rather than acknowledging earlier source metadata for later
bytes. The existing request identity must be preserved when investigating it.

Contending copy or admission calls return a bounded busy refusal instead of
waiting indefinitely for the checkout lock. Lock-access failures return a bounded
error without exposing the underlying filesystem diagnostic.

An admitted or still-leased job prevents another refresh of its checkout. For
measured jobs, exact request replay also finds completed original records after
their leases have been released. It returns the retained receipt without copying over job output;
new submissions still require a byte check. CI uses a prepared verified copy
instead of recopying a subsequently changed shared deployment. Unused nullable
content fields do not alter legacy request digests. Older runtime capabilities
do not authorize the new source contract; update through the supported lifecycle
before relying on it. This contract adds no operator role or credential grant.

A matrix checks every child's measured-source requirement and every supplied
measurement before admitting its parent. A missing measurement in any new
materialized child refuses the batch before any parent, child or launch.

## Commands that need no project files

`sb job-start --remote NAME --no-source -- COMMAND` uploads nothing. Use it for a
command that needs only the server, such as a status check or a script that is
already there. `--project-dir` may then be any directory, with or without Git; it
only says which project the job is listed under.

- The command runs as the server's user, on the server itself, like any `job-start`
  command. It is not in a container.
- It starts in `$SANDBOX_HOME/runtime/hosting/no-source/<id>` on the server, one
  folder per project. Files that a command writes there stay for the project's next
  `--no-source` job. Sandbox does not delete them.
- Every request has its own workspace name, so these jobs do not wait for each other
  or for the project's other jobs.
- `sb` as the command is the server's own `sb`. No instance is started for it.
- `--local`, `--workspace`, `--cwd-relative`, `--exact-project-dir` and the
  `--source-*` options are refused with `no_source_conflict`.

The readiness check, the time limit, the output and `job-status`/`job-output` are the
same as for other jobs. With a storage floor, the job is refused with
`remote_storage_floor` while the server's free space is below the floor. It reserves
nothing. The option needs no server update, because nothing new is sent to the server
([0031](decisions/0031-jobs-without-a-source.md)). A server older than this version keeps
the small workspace record of each such job.

## Commands that look like they hold a credential

A job's command is stored and shown later, so a command with something that looks like
a password or token is refused with `credential_like_argv`. Nothing is stored, sent or
run, and the same command is refused again. Pass the value on stdin, from a file in the
project, or through `sb secrets run`.

## Normal operation

`job-list --json` returns bounded summaries, not stored command, submission,
environment, result, or output payloads. Use `job-status JOB` and `job-output JOB`
for those detail surfaces. Each CLI/MCP page is capped at 512 KiB and carries
`page.schema_version: 2`, `row_format: summary-v1`, `has_more`, `next_cursor`, and
`completeness`. CLI continuation is `--cursor-job-id <page.next_cursor>`; MCP keeps
its opaque `cursor`/`next_cursor` fields. A byte-limited page never consumes the
first omitted row. An older controller's missing completeness metadata remains
unknown. A response above the existing 1 MiB transport limit fails with a safe
`response_too_large` diagnostic; use a smaller limit until that controller is
updated through the supported lifecycle.

`job-list` and one-shot `job-status` (without `--wait`) show a fixed `operation` label and `timing` in
seconds. Use the operation label to compare like jobs, such as `host stack up`
or `host status`. Other server CLI jobs show `server-cli`. Compose and WordPress
commands use `runtime-exec` and `wordpress-exec`. A detached resource scan
uses `resource-scan`. The labels carry no
paths, arguments or output. `accepted_to_start_seconds` measures how long
the host took to start the job. `queued_seconds` covers its last recorded queue
entry through start or pre-start completion. `run_seconds` covers start
through finish, and `total_seconds` covers acceptance through finish. An
interval with a missing endpoint or a clock reversal is `null`. These times
start at host acceptance, after client connection and source transfer.

Cancellation can be repeated while a job is cancelling. `job-cancel JOB --force`
revalidates the original process identity and escalates to its owned group.
A concurrent terminal transition returns its observed result without signaling a
replacement process. A cancelling result still needs a terminal status observation.

A terminal job's `result_json` records whether its owned work is proven stopped:
`owned_work_stopped`, `stop_error` and the `owned_descendants` the supervisor saw.
A deadline, stall or cancel stop records `true` once the command's process group is
empty; a cancel that arrives after the group already exited by itself gets the
full check below instead. A job that ends by itself (`succeeded` or `failed`)
records `true` only when, before the supervisor reaps the command, nothing in its
process group or session still runs, no descendant it saw is still running,
nothing still holds the job's output pipes and, on Linux, no same-user process
still carries the job's `SANDBOX_DURABLE_JOB_ID` in two scans of `/proc`. A
same-user process whose environment cannot be read (a non-dumpable one, such as
OpenSSH's per-connection `sshd: owner@notty` or a Tailscale SSH
`tailscaled be-child ssh` incubator) is skipped when its `/proc/<pid>/stat`
start time is earlier than the command's. It is also skipped when its cgroup v2
path (`/proc/<pid>/cgroup`) lies outside the supervisor's own cgroup subtree and
the user manager's `user@<uid>.service`: a fork inherits its parent's cgroup and an
unprivileged process cannot move into another login session's scope or a system
cgroup, so a container's process (`docker-<id>.scope`, such as a renderer's
non-dumpable `chrome` running as the owner's UID), a system service's, or a
concurrent job's in its own SSH session is never the job's. This assumes the
supervisor runs where Sandbox starts it (an SSH session scope or a `systemctl
--user` unit), with no other delegated cgroup above it. Unreadable, cgroup v1 or
hybrid paths, or an unknown supervisor cgroup, leave the walk below to decide.
Container processes never carry the job's ID, so a container the job started,
readable or not, is not counted. Otherwise its parent chain (field 4 of
each `stat`) decides. Only the supervisor's own ancestors, the supervisor, the
command and init can adopt an orphaned job process, so walking up from its
parent: reaching one of those fails the check (`process_environment_unavailable`);
a parent whose readable environment carries the job's ID fails it
(`job_environment_running`); a parent outside that set that started before the
command proves the process is not the job's, and it is skipped; any other parent
continues the walk. A parent that cannot be read, one that started after its
child (a reused PID), a chain deeper than 64, a start time that cannot be read and
an unreaped non-dumpable zombie all fail the check
(`process_environment_unavailable`); a process that exits during its walk is
skipped. So an owner's SSH session opened while the job ran no longer blocks the
proof when the root server process above it started before the command, as the
`tailscaled` behind each Tailscale SSH session the joined exec client opens to
poll `job-status` does. When the check fails, the takeover refuses with
`host_target_busy`, as before. The environment scan has a 2 s limit, like each `ps` call;
one that runs out fails the check (`process_environment_scan_timed_out`), and the
job still ends and releases its leases as usual. A failed check records `false`
with the reason in `unproven`; the lifecycle and exit code are unchanged. A process
that left both the group and the session and also cleared its environment or
changed user is not detected. `interrupted` jobs never record the proof. Exec lease
takeover, `job-reconcile --job-id` and stack source repair rely on it, and each
also checks for live processes itself.

The supervisor lists its job's process group with `ps` soon after launch, then ever
less often, down to once a second. On Linux it also reads the job's own process tree
from `/proc` every 50 ms, so a process that leaves the group in between is still
recorded. A `ps` that fails or times out (2 s) says nothing
about the job: a running job goes on with the last answer, and a stop still sends
SIGTERM and then SIGKILL to the group. Only an answer counts as proof that the group
stopped; after SIGKILL the supervisor keeps asking for up to 10 s more. Without that
proof it records `supervisor_stop_uncertain`, leaves the job `cancelling` with its
slot and leases, and exits. Reconciliation settles such a job later (see
[After a restart](#after-a-host-restart-or-supervisor-failure)).

The examples use the repository launcher (`./sb`). From another checkout, use
the installed `sb` command; the command surface and selectors are the same.

Use a finite timeout for every long-running command, a reusable workspace for
development, and isolated labels for matrix cells:

```sh
./sb exec --remote NAME --workspace node-unit --timeout 3600 --detach \
  --request-id node-unit-tests-1 -- npm test
./sb e2e --remote NAME --workspace e2e-dev --timeout 7200 --workers 4 --json
./sb job-status JOB --json
./sb job-output JOB --stream combined --cursor CURSOR --max-bytes 65536
./sb job-output JOB --stream stderr --tail-bytes 8192 --wait-seconds 2
./sb job-metrics JOB --remote NAME --limit 500 --json
```

`sb e2e --remote` returns once the isolated shard jobs are accepted. Run the
printed wait command to get their results. Each shard checks the server's
Playwright toolchain and can fall back to Sandbox's versioned Docker runner
when Node, npm tooling, or browser dependencies are missing. The fallback
uses a root npm or pnpm lockfile and reports setup failures in the shard job
before provisioning WordPress. See [E2E browser preflight](e2e-browser-preflight.md).

Remote `exec` without `--detach` waits for the accepted job's terminal status and
exits nonzero unless the job succeeded. On an attached human terminal it prints
bounded retained-output pages as they arrive. JSON and non-terminal callers wait
the same way, then return one bounded output page with the terminal result; use
the returned cursor with `job-output` when `has_more` is true. The caller wait is
limited by the resolved job deadline plus a five-second status-observation
allowance. Retrieving the final output page can add at most one bounded
25-second transport call, so the total caller wait is at most the resolved job
deadline plus 30 seconds after acceptance. Live status and output requests also
have finite transport timeouts. A failed status read, or a failed page of live
output, does not end the wait. If the status is still unreadable at the limit, the
command exits 75 and prints the `resume_cmd`. A job that is readable but not finished
by then, or a final output page that cannot be read, exits 1 with the accepted job
ID. `--detach`
returns the accepted job ID immediately; wait for it with the receipt's `resume_cmd`.

### Wait for a job with one command

Every accepted receipt that `sb` prints for a person or an agent carries two commands.
Plain output prints them on stderr, so stdout keeps the bare job ID.

- `resume_cmd` is `sb job-status JOB --remote NAME --wait --follow-children`. It waits up
  to 300 seconds and follows the child jobs of a `host` command.
- `background_wait_cmd` is the same command with `--max-seconds` set to the job's own
  time limit, at most 7200. Use it where a command can run in the background. A job
  whose limit is 300 seconds or less gets only `resume_cmd`.

Both exit 0 when the job and its children succeeded, 1 when one failed, and 75 when the
job is still running or status reads are unavailable. After 75, run `resume_cmd` again.
A failed status read means "not known yet", so the wait goes on to its limit. Only an
answer that will not change ends it after four reads: no such job, no such remote, or a
refused or unapproved Tailscale SSH login.
`sb test --remote NAME --wait` also exits 75 when a read failed and no later read showed
the end of the job. It exits 1 as soon as a status read gives an answer that will not
change, also after output was shown; so does `job-output --remote NAME --follow`.
`job-start --wait` prints the accepted job ID and resume command on stderr before it
starts waiting, including with `--json`, so an interrupted wait can be resumed.
`--wait-timeout` is another name for `--max-seconds`. Remote status reads start at
two-second intervals and back off to at most 20 seconds while the state is unchanged.
State changes and newly followed children start again at two seconds. The parent,
children and final diagnostic reads share one wait budget. A remote read also spends
that budget on registration metadata lookup, control transport and SSH setup. On a
joined remote the budget also ends an HTTP answer that arrives too slowly, and closes
its connection.

`sb host stack up`, `sb host stack down` and `sb host apply` also accept `--wait`. It
has up to 480 seconds to observe the server job and its apply job and read their
retained output. It prints one document with
the receipt, the outcome, and the command's own result under `result`. The exit codes
are the same. Without `--wait` these commands print the receipt and return at once.
On a joined remote `sb host status --name` and `sb host plan --name` always wait, and
print the command's own answer in place of that document. A plan that fails on its
`blockers` exits 1. Read them with `--json`, which prints the whole answer, or in the
job's output (`sb job-output JOB --remote NAME`): in text mode the command reports only the
failed job and the digest or end of its log. If a successful read job's
complete answer cannot be retrieved in time, the command reports
`host_result_unavailable` with the job ID so its retained output can be read separately.

### The digest of a finished job's log

After a job has ended and its slot is free, its supervisor gives a child process 5 seconds
to write a digest of the log, at most 4 KB, to `output/digest.json` in the job's folder. `sb job-status JOB` and a wait on the
job print it, with `--json` as `log_digest`. In plain text it takes the place of the raw end
of the log.

- It quotes the log and judges nothing. The verdict is the job's state and exit code.
- A job that did not succeed shows the names of the failed tests with their first error
  line, the last summary lines of the test runners, the last error lines, and the last 5
  lines of the log where those do not have them already. A job that succeeded shows only
  the summary lines.
- It knows PHPUnit, Vitest, Python `unittest`, Node's test runner and Playwright, also
  inside the result of `sb ci run`.
- The first line is `only the end of the log was read` when that is so: more than 1 MiB or
  20,000 lines in a stream, output that was cut before it was stored, or a CI cell cut at
  `--output-limit`.
- It is redacted like the log, after CI JSON and colour codes are decoded, and again before
  it is written. It has the log's permissions and is removed with the log.
- Without a digest a status reads as before. That is the case when there was nothing to
  quote, the disk was full, the 5 seconds were over, or the job ran on an older runtime.
- A plain status never waits for a digest. A wait that saw the job fail looks again for up
  to 2 seconds.
- A matrix parent does not carry the digests of its children. Read the child's status.

`job-output --stream` is for retained `combined`, `stdout`, and `stderr` logs.
Output belongs to the job ID, even when successive jobs reuse a workspace.
Remote reads reject pages whose job ID or stream differs from the request.
Resource samples are a separate bounded control-plane document retrieved with
`job-metrics`; use `job-status` for the live health summary.

### Source files in remote jobs

Remote `job-start` stages the exact project working tree, records its source
commit and dirty-tree digest, and runs the command in the selected workspace.
Keep public helper code and synthetic fixtures inside the project tree, then
pass their project-relative paths and use `--cwd-relative` when a helper lives
below the project root. Credential-like command values are refused. Keep real
credentials out of both argv and every transferred project file.
Two typed values pass even under a name such as `SANDBOX_SECRET_CANARY_*`,
because neither can hold a credential: a digest-pinned image reference
(`NAME=registry/path@sha256:<64 hex>`) and a numeric `NAME_UID=`/`NAME_GID=`.
A tag reference, or any other value under a secret-like name, is still refused.

```sh
./sb job-start --remote NAME --project-dir . --workspace pg-reopen-canary \
  --timeout 300 --request-id pg-reopen-canary-1 --cwd-relative . -- \
  python scripts/reopen_canary.py --fixture fixtures/reopen-canary.json
./sb job-status <job-id> --remote NAME --wait --follow-children
./sb job-output <job-id> --remote NAME --stream combined --max-bytes 65536
```

The helper and fixture must already be in the submitted project tree; a path in
argv does not upload an external file.

### Selecting the remote instance and workspace

`exec --remote` runs in the instance that `ensure --remote` created for the
same project and workspace label. The remote instance lives in the remote
registry, so `exec --project-dir DIR --remote NAME` does not need a local
instance. Because remote exec deploys the project's working tree first, the
project is the selector: an explicit `--instance` must name that project's
instance (`<project>-workspace-<hash>`, as printed by `ensure --remote`), and a
different one is refused with `remote_instance_mismatch` instead of running in
the cwd's project. Pass `--project-dir` (and `--workspace` for a non-default
label) to target another project.

When the remote workspace copy cannot be refreshed, the error names the failed
stage, the OS cause, the blocking entry with its owner uid, and a `next_step`.
The common case is a container that wrote root-owned files (for example
`node_modules` or `.pnpm-store`) into the workspace; the Sandbox user cannot
move them.

Sandbox repairs that ownership itself, in two places. After every remote
`exec` and `sb ...` job command, the controller runs
`sb exec --local --repair-workspace-ownership` in the workspace: a one-off
container of the instance's service (`--user 0:0`, `--no-deps`) runs
`find ... -exec chown -h UID:GID` over only the host sources of compose bind
mounts that lie inside that workspace. Each source is mounted again at a fresh
path with nothing nested beneath it, so a root-owned mountpoint hidden under a
named volume (for example `node_modules`) is repaired, and no volume content or
path outside the workspace is reached.
It is bounded (300 s), prints one stderr line, and always exits 0, so the job
keeps the exit status of the command it followed. Before a refresh, a refusal
whose detail is `EACCES`/`EPERM` on an entry not owned by the Sandbox user
triggers the same repair once and one retry, so a workspace polluted earlier
(or by a run killed before its repair) heals on its next run. If the retry
still fails, the error says a repair was attempted. The repair needs the
workspace's instance to be provisioned (its compose config resolvable) and an
image with `find` and `chown`.

A workspace without a provisioned instance, for example one where a job script ran
`docker run -v "$PWD":/app` itself, is repaired by the refresh. When it is refused
because of another user's files, it starts one container that sees only that
workspace folder, has no network and may only read folders and change owners
(`chown -h`, so a symlink is changed and never followed). Then it tries once more.
It is stopped after 60 s and uses an image the host already has: `alpine:latest`,
`nginx:1.27-alpine`, `redis:7.4-alpine`, `caddy:2-alpine` or `php:8.3-cli`. It pulls
nothing. The refusal stands, and the entry must be removed or chowned as root on that
host, when:

- none of these images is there, or Docker is older than 25;
- Docker is rootless or maps user IDs, so its root is not the host's;
- a container that still exists, running or stopped, mounts the workspace, a folder
  in it or a folder above it, itself or through a named volume. Its files, for example a
  database's, may need their owner. Remove the container first.

`workspace status|reset|destroy --remote` select the one record with the label
that belongs to the project. Live records are searched first (up to 500), and
destroyed ones only when no live record has the label. Unattributed legacy
records are listed under every project and are not candidates. A record listed
twice, as its index row and as the legacy `workspace.json` leaf its own
`legacy:<namespace>:<label>` alias covers, counts once. If more than one
workspace remains, the refusal `workspace_identity_ambiguous` names their IDs
in `error`, `next_step` and `workspace_ids`, and lists `candidates` with status
and source; rerun with `--workspace-id <id>`. No record with the label is
`workspace_not_found`.

`workspace status` text output prints the lifecycle state for a workspace that
is not ready, for example `rev-head: destroyed (ws_...)`, instead of `ok`. The
JSON record carries the same value in `state`.

`workspace destroy` on a job-reference workspace (one a `job-start` registered)
removes the workspace directory and marks the record destroyed, but keeps the
deploy-src checkout the job ran in, because the workspace never owned it. The
result says `checkout_retained: true`; over `--remote` it also carries
`checkout_retention` with the reason and the commands that remove it:
`./sb workspace reap --remote R --dry-run` names the checkout,
`./sb workspace release <checkout-name> --remote R` marks it done and
`./sb workspace reap --remote R --confirm` removes it under the reclaim
safety rules. `job-start --cleanup-policy always` likewise removes only a
CI-materialized checkout (`kind: ci`, workspace mode `isolated` or
`ephemeral`); every other job reports `cleanup_state: retained` and its
checkout goes through the same release and reap.
## Job slots and resource floors

The scheduler runs on the host that owns the job registry, so its limits are
that host's own machine config, the `jobs.scheduler` block of its
`sandbox.local.yml` (or `sandbox.yml`):

```yaml
jobs:
  scheduler:
    max_parallel: 4          # 1-32, default 2
    min_free_memory_mb: 512  # at least 512 (the default)
    min_free_disk_mb: 2048   # at least 2048 (the default)
```

Show or set it with `sb job-policy`, locally or on a remote:

```bash
./sb job-policy --remote <remote> --json                      # show
./sb job-policy --remote <remote> --max-parallel 4 --json     # plan only
./sb job-policy --remote <remote> --max-parallel 4 --confirm --json
```

Bad values are refused before anything is written or sent, with
`job_policy_invalid_max_parallel`, `job_policy_invalid_floor`,
`job_policy_unknown_key` or `job_policy_invalid`. The command writes the whole
validated block. The scheduler re-reads the block at every admission, so a
change applies to the next submitted or queued job; running jobs and the remote
service keep running. If a hand-edited block is invalid, admission stops and
queued jobs carry the error code as their `queue_reason`; `job-policy` with new
values replaces the local block and repairs it. A bad block in the checked-in
`sandbox.yml` survives a local write, so the command refuses with
`job_policy_invalid_base_config` before writing; fix it in that file. Lowering `max_parallel` below the
slots in use admits nothing until enough running jobs finish.

`job-list` (with or without `--remote`) carries a `slots` object with
`max_parallel`, `in_use`, `available`, `queued`, both floors and
`policy_error`; `sb remote service diagnostics <remote>` reports the same as
`data.job_slots`. Both need a runtime at control protocol 23 or later.

### Admission order

Queued jobs start oldest first across the whole host, by acceptance time and then
job id, whichever client is polling (spec 083). An older job that cannot start for a
reason of its own does not hold up younger jobs: one whose workspace is busy (under the
normal sharing rules), one waiting on a dependency or a sync generation, or a matrix or
plan parent. A younger job waits only for older jobs that could take a free slot now,
and `queue.position` counts exactly those, host-wide. `job-list` shows the same number as
`queue_position`, or null for a queued job that waits for something other than a slot.

A nested job (one with a parent job, such as the apply a `server-cli` stack job
submits) runs on its parent's slot when the parent is running with a slot of its own
or a borrowed one. One slot covers one line of nested jobs: a new nested job may
join only when every active job already running on that slot is one of its own
ancestors. It then takes no slot and does not wait behind older queued jobs, so parents that hold every
slot while waiting on their children can no longer deadlock the host. A parent's
second concurrent child, and the child of a cancelling parent, take a slot as usual.
When the parent ends first (a stack `up` submits its apply and returns), its slot
passes to the borrowing child, or to the nearest borrowing descendant, instead of
being freed, so a running job always counts against `max_parallel`.
A running parent and its line share the slot whether or not the parent is idle while it waits. If a client from before this rule frees a holder's slot
without handing it over, the next reap gives each uncovered running job a slot
of its own, which keeps counting against the limit.

Two small reserved lanes sit beside `max_parallel`, so a seconds-long step never
waits behind long applies. Each takes a job ahead of older long jobs but keeps the
workspace, instance and resource-floor checks:

- the fast lane (decision 0002): a top-level `server-exec` job, or a `host follow`
  control command, with a deadline of 120 s or less; `SANDBOX_JOB_FAST_LANE_SLOTS`
  slots (default 2, at most 4);
- the short lane (decision 0015): a top-level `exec` job (`sb job-start`) with a
  deadline of 300 s or less and a cancel grace of 30 s or less (the default is
  20 s); `SANDBOX_JOB_SHORT_LANE_SLOTS` slots (default 2, at most 4). Short jobs
  start in order among themselves. Pass `--timeout 300` or less to a short read
  step to use it. The lane goes by the deadline the supervisor enforces, not by
  what the command does.

Both counts are environment variables of the runtime service, not `jobs.scheduler`
keys, so the policy keeps its wire shape.

A queued job's `queue_reason` names why it waits: `capacity_busy` (every
`max_parallel` slot is held, whether or not older jobs also wait), `queue_order`
(a slot is free but an older job that could start goes first, or an older short
job waits for the short lane), `workspace_busy` (another job holds its workspace), `instance_busy` (another
WordPress exec holds the instance), `resource_floor` (free memory or disk is under the
floor), or a `job_policy_*` code. Rows queued by a runtime from before decision 0015
show `workspace_or_capacity_busy`, which admission still reads the same way. A lane
job's queue position counts the older long jobs it will pass.

Admission does not wait for anyone to read a status. A drain offers free slots to
queued jobs in order and stops at the first host-wide refusal (no slot, the resource
floor, an invalid policy); with no slot free it still starts nested jobs that can run
on their parent's slot, and jobs a free reserved-lane slot admits. It runs:

- when a job's supervisor finishes and releases its slot;
- when a status read or a cancel releases a slot;
- at the start of every `sb job-*` command and MCP job tool, after the existing
  reconciliation;
- every 20 seconds in the remote control service, which also runs that
  reconciliation, so a running job whose supervisor is proved gone frees its slot
  without any command.

One pass ends at the newest job that was queued when it started. A status read of a
queued job runs that drain before it looks at its own job, and its
own job starts only when no older job waits, so a frequent poller never jumps the queue. Read commands can therefore start other
queued jobs. A job that is live but silent past its stall threshold keeps its slot
unless it was submitted with `--cancel-on-stall`; pass that flag for unattended runs.

## Readiness before submission

`./sb remote readiness [NAME] [--project-dir DIR] [--json]` (MCP
`remote_readiness`) answers whether the project can run on the remote now,
one row per aspect: `registration`, `reachability`, `runtime_compatibility`,
`capacity`, `ownership_repair`, `jobs`, `handoff`. `jobs` makes the check that every job
submission makes first (does the installed runtime take jobs from this registration?). Each row is `ready`, `not_ready`,
`unknown` or `not_applicable`, and every `not_ready` or `unknown` row carries
a `./sb` remedy. The rows run concurrently under a 60 s deadline; a row that
does not finish is `unknown` (`timeout`). A project with no remote reports
every row `not_applicable`. When capacity is `missing_pool_evidence` and the
range inventory is complete, `data.proposed_range` carries a range and its
`assign_command`.

Explicit readiness also shows the three disk safeguards in
`data.disk_safeguards`.

- `hosted_stack_min_free_bytes` is the hosted stack admission minimum from
  `sb host stack limits --remote NAME`. The default is 20 GiB.
- `job_scheduler_min_free_mb` is the job scheduler's minimum before starting
  work, from `sb job-policy --remote NAME`. The setting uses MiB and defaults
  to 2,048 MiB.
- `remote_reservation_floor_gb` is the configured free space in GiB that covered
  source transfers and jobs must leave after accounting for reservations.
  Zero disables this configured floor. Operations with their own storage
  admission rules still apply those rules.

An unreadable policy is `null`. These are policy values for different admission
points and filesystems, so the readiness rows can be ready while an individual
operation later refuses for lack of space.

Every remote submission (`test`, `run_tests`, `e2e`, `ci run`, `exec
--remote`, `job-start`, `job-matrix`, detached resource jobs, `ensure
--remote`) runs the same check before any source byte leaves the machine and
refuses on the first `not_ready` row with `remote_not_ready_<aspect>`,
`status: blocked` and `bytes_transferred: 0`. The refusal is an admission
refusal, so every CLI `--json` and MCP caller returns the same envelope
(`code`, `detail.{aspect,reason}`, `remedy`, `side_effects`); human output
prints the remedy. `ensure --remote` checks readiness before its own
reachability guard. `unknown` and `not_applicable` never refuse; capacity
admission still runs during the deploy. A probe still running at the 60 s
deadline runs on a daemon thread and never delays the answer or the exit.
An OpenSSH connection timeout reports `reachability: unknown` with
`probe_state: timeout`. Job control reports `remote_ssh_timeout` and keeps
uncertain submission acknowledgements as `acceptance_unknown`. A confirmed
receipt can be resumed with `job-status`, and an uncertain acknowledgement
can be inspected by request ID.
A provisioned, unjoined remote whose unit predates protocol declarations can
pass job readiness when its installed CLI reports the required job contracts
and matches the recorded ownership marker and observed runtime revision.
This readiness check applies when strict runtime mode is disabled.
A capacity verdict is published before its optional range proposal, so a
slow proposal never hides a completed `not_ready`. Ownership repair is
`not_applicable` when the remote's registry holds no instance for the
project's workspace (looked up by project, not by a predicted name). An
unknown, unprovisioned or ambiguous remote is refused as
`remote_not_ready_registration` on every submission path, including when
target resolution fails before the gate runs and MCP `run_tests` automatic
selection.

Selection is told, never guessed (spec 063 US3). The refusal's `detail`
names what to fix: for `unknown_remote` the refused `name`, its
`name_source` (`caller` for `--remote`, `declaration` for `runtime.remote`
in `sandbox.config.json`), the `registered` names and a `hint`; for
`ambiguous_remote` the eligible `candidates`; for `remote_not_provisioned`
the `./sb remote provision NAME` remedy. Names are bounded to 50 and must be
name-shaped, and human output prints the same facts. The envelope, the
readiness result, successful MCP `run_tests`, `job_start` and `job_matrix`
results, and the `sb e2e`/`sb ci run` JSON (which MCP `run_e2e`/`ci_run`
return unchanged) carry `remote_selection`, taken from the target the command
itself used; a successful local MCP run reports `local` (`explicit`, `profile`, `single-configured`, or null
when no remote could be chosen); a refusal raised by the gate keeps the
selection of the caller's own resolution. Nothing falls back to a local run: MCP `run_tests` with no selector
refuses every resolution failure except a project Sandbox cannot load, which
keeps the historical local PHPUnit path. A local run needs `--local` (MCP
`local=True`); when the project declares a remote whose registration fails
or whose stored proof has a `not_ready` row, the CLI prints `remote_selection:
local; the declared remote 'NAME' is not ready: ASPECT (REASON)` on stderr,
and MCP `run_tests`/`job_start`/`job_matrix` and the `e2e`/`ci` JSON add
`{remote_selection: "local", declared_remote, failing_aspect, reason}` to the
result. A local `--async` e2e or CI coordinator is launched with `--local`, so
it cannot select the declared remote again. The notice follows the
command's project (the working directory when `--project-dir` is omitted) and
its `--config-file`, reads the stored proof and never probes, and uses the
target resolver alone, so it opens no job or workspace store and runs no
reconciliation; it is skipped inside durable jobs, where a
remote runtime runs its own co-located `--local` children. The CLI's
successful `test`/`job-start` JSON does not gain `remote_selection`: those
producers' keys are part of control protocol 3 (`sandbox/remote_runtime/shapes.py`). A bare `sb exec` with no local instance
stops at instance routing before it resolves a target; pass `--remote`. The gate reuses the caller's resolved target, so an
explicit `--config-file` survives it. Handoff is recorded only when the ensure
and the exec passed gates at the same revision and generation. `ensure
--remote` returns the same `blocked` envelope inside its usual error object,
and the async `run_e2e`/`ci_run` launches wait long enough (120 s) to return
it.

A passing check is stored per remote and project under
`$SANDBOX_HOME/runtime/readiness/<remote>/` (0600) and reused for 300 s while
the runtime revision recorded for the remote is unchanged. A `not_ready`
proof is never reused. `remote service migrate`, `remote provision`,
`remote up` and a confirmed `network-range assign` delete the remote's proofs
and rotate its generation token before their first remote write and again
after the change, so a check already in flight when they ran publishes a proof
that is never reused. If the proofs cannot be withdrawn before the change, the
command refuses with `readiness_invalidation_failed` and changes nothing; a
failure after the change prints a warning naming the directory to delete.
The `handoff` row turns `ready` once `ensure --remote` and then `exec
--remote` both succeed at the installed revision. `sb doctor` lists the rows
for the remote the focused project declares, registered or not.

## Ordinary hosted apply admission

Process observation uses a real boot-session identity. An active record written
by an older client with a hostname-based identity remains unresolved when read
by this version: a format mismatch cannot prove supervisor loss, release its
workspace, authorize a signal, or create recovery authority. Missing/denied
identity telemetry is also distinct from a proved absent PID. Terminal records
are never rewritten to repair an earlier incorrect reconciliation.

Status health is `unknown` when process ownership cannot be observed or its
boot format is unsupported. A stale heartbeat from a still-owned supervisor
does not make the job terminal. Status uses the classifier's explicit
`supervisor_identity_valid` observation; an unavailable later probe cannot turn
a stale heartbeat into proved ownership loss. Expired workspace/capacity leases remain held
for nonterminal jobs; expiry alone cannot admit overlapping work. Terminal or
missing-job leases can still be reaped by the lease owner.

When validating a changed controller, use a separate `SANDBOX_HOME` for all
job commands. Job service startup reconciles its whole ledger. Older clients
must not share a ledger with newly running jobs that use an identity format
they cannot interpret; complete those jobs or isolate the controllers first.

Feature 054 makes a durable recovery context mandatory for ordinary
`host apply`. The retained job must bind the application checkout, its full
source commit, the original request ID, and the live child identity. Sandbox
commits and reads back the existing recovery receipt before source transfer,
initializer/runtime/route effects, or a generation advance. A delivery journal
row is diagnostic history; it cannot replace that receipt.

Use the application checkout as the job project and call the full absolute
Sandbox executable in the child command:

```sh
/absolute/sandbox/sb job-start --local --project-dir /absolute/app \
  --source-commit FULLHEAD --request-id ORIGINAL --timeout 900 -- \
  /absolute/sandbox/sb host apply --project-dir /absolute/app \
  --remote registered-remote --environment staging --confirm --json
```

The application commit (`FULLHEAD`), Sandbox source/control revision, and
installed controller runtime revision are separate facts; the installed runtime
is accepted when its control protocol serves this controller (spec 061, see
`remote service status` → `compatibility`), or only at the exact revision under
`--strict-runtime`. A runtime that speaks an older protocol than the controller
still runs remote jobs when the job and workspace payloads have not changed
since the protocol it speaks: `verbs.job.exec.since` in
`sandbox/remote_runtime/control_shapes.json`, kept by
`python -m sandbox.remote_runtime.shapes --write` (decision 0014). Do not start a job
from the control checkout merely to obtain a job ID. A direct apply with only a
request flag, or a legacy direct caller without a durable receipt, is fenced
with `recovery_context_required` before effects.

After submission, retain the original job ID and read terminal status and
bounded output. If the response is lost or admission is interrupted, inspect
the original request with `./sb delivery inspect`; do not submit a new request
identity. A separately authorized continuation uses the existing `host
recover` command and a distinct recovery request. Identity-only target proof
may report partial optional telemetry, but required resource policy remains a
separate gate.

The W11 deployment trace uses the same executing Sandbox executable, controller,
`SANDBOX_HOME`, and original control `--project-dir` for capability, start,
record, owner-status, owner-record, and inspect. `--trace-request-id` resolves
an invocation before its trace ID is known; `--trace-id` selects the retained
trace, and `--mutation-id` is allowed only with that trace ID. Trace writers
use immutable original IDs and monotonic readback; lost or ambiguous
acknowledgements never justify a new job or workload request. Preflight command
success, the main command result, and query-time joined deployment evidence are
separate values. Candidate trace source and installed-controller capability
remain pending verification.

Phase-job `submission_digest` values are producer-recorded candidates that the
native job owner independently recomputes from retained role and command
identity; private argv and environment are excluded. The trace adds no new
`job-status` surface: existing `job-status` reports lifecycle, while
trace-owner-status reports publication receipts.

If local `job-status` returns `job_not_found`, it has not inferred a remote.
Run `./sb remote list`, then repeat the same observation with the explicit
`--remote NAME` selector. This returns a structured error rather than a Python
traceback, and never resubmits the job.

`job-output` accepts exactly one retained-output position selector: an opaque
cursor, a byte offset across the rendered stream, a trailing byte count, a line
count, or an RFC 3339/Unix-seconds `since` timestamp. Its bounded long-poll
interval is 0-20 whole seconds; zero disables a one-shot wait. Output page
sizes are bounded to 1-262144 bytes. The CLI and remote transport reject
values outside either bound before target lookup, so an invalid remote query
returns a stable `invalid_output_query` envelope instead of a traceback.
`job-output
--follow` is a client polling loop over retained files and converts a validated
zero into its one-second polling wait. `full`,
`smart`, `errors`, `sampled`, `quiet`, and declarative custom profiles affect
presentation only; complete output remains retained until cleanup/retention
policy removes it. A plain page that was cut at its size limit says so on stderr, with
the command for the next page. Sandbox removes text that looks like a secret when it
stores output, and base64 often looks like one. A page with such a removal carries
`data_removed: true` and a `warning` in JSON, or a warning on stderr; do not decode
base64 from it. Output pages preserve the existing `bytes_read` page-accounting
semantics and add `rendered_bytes` as the exact UTF-8 size of the final returned
`data` string. This includes replacement characters and profile filtering; for
base64 pages it counts the returned base64 text bytes.

Remote follow bounds the health/status check after every output page. If remote
process-identity inspection does not answer within five seconds, follow stops
with a redacted status-unknown recovery envelope. Resume with `job-status` or a
non-follow `job-output` read.

Remote E2E submits a durable matrix parent with one isolated workspace leaf per
Playwright shard. Each leaf runs exactly one `--shard=i/N` coordinator, so its
status, output, retry, and failure retention remain independently observable.
Use `--local` only when deliberately keeping the coordinator local.

If a remote control call cannot return a valid acceptance or retained-output
receipt, the CLI emits one redacted `remote_job_transport_error` envelope (or a
bounded human error) and exits non-zero. The envelope marks acceptance as
`unknown` for submission operations; it never invents a job ID or implies that a
retry is safe. A malformed or truncated control response is never echoed from
stdout as an error detail, so retained job pages cannot become traceback text.
A command longer than 65536 bytes is refused on the controller, before the source
is uploaded: `job_submission_too_large` with `status: refused` and
`acceptance: not_accepted`, so nothing was submitted. A server whose free disk
is below the reserve of job storage refuses with `job_storage_low` before it writes
a job. The controller shows that message but still reports the acceptance as
`unknown`.
Inspect remote job state before replaying the request.

### When the answer to a submission is lost

The connection can drop after the server accepted a job, or the answer can fail its
checks. If the submission had a request ID, `sb` then looks for that ID once: one
`job-list` for the project and one `job-status`, at most 20 seconds together, on the
server registration the submission used. It never submits again.

When exactly one job has the ID and it is this very submission, the command goes on
with that job's receipt, marked `receipt_recovered: true`. That needs an ID that `sb`
made for this submission, as `job-start` does when you give none: no earlier submission
can have used it. The job's status must also show that the server queued it or that its
supervisor started. The server records a job before it launches it, and a launch can
still fail. A job that was queued is recovered even if its later launch failed: the receipt
then has `lifecycle: failed`, and `--wait` exits 1. An ID you pass with `--request-id` may have been used before. The digest also covers the server's definition of the output profile, which
no read returns, so `sb` cannot rule out that the server refused this submission as a
conflict. The error then has `lookup: unproven` and names the job.

`sb` compares the project,
workspace, policy and source shown by the list. Only if they agree does it read the
job's status and compare the request digest, which covers everything that was sent,
the project folder on the server and the retry lineage. A `job-retry` that used the
same ID is never taken for the submission. That status read is an ordinary
`job-status`: like any other, it can start a waiting job in the server's queue or
record that a job has ended. Otherwise the acceptance
stays `unknown`. The error then has `detail.lookup_cmd`, the `sb job-list` command that
lists the project's jobs on that remote, and `detail.lookup`:

| `lookup` | Meaning |
|---|---|
| `no_match` | none of the project's latest 200 jobs has the ID; the server may still be accepting it, so look again before you replay |
| `ambiguous` | more than one job has the ID |
| `mismatch` | a job has the ID but differs from what was sent |
| `unproven` | `detail.recorded_job_id` has your `--request-id` and everything that was sent, but may come from an earlier submission; check its `accepted_at` with `job-status` |
| `not_launched_yet` | the server recorded `detail.recorded_job_id`, but not that it was queued or started, so its launch may still fail or may have been stopped; run `lookup_cmd` again |
| `launch_failed` | the server recorded `detail.recorded_job_id`, but could not launch it at once, so its command did not run |
| `failed` | the server could not be read |

Without a request ID there is nothing to search for, so only `lookup_cmd` is given.
`job-start` makes an ID when you give none; `exec --remote` uses only the one you pass,
and `test --remote` sends none. After a refusal with a code or an error message no lookup
runs, because the answer was not lost. A refusal with neither counts as a lost answer. `host` commands on a joined remote have [their own recovery](#a-server-cli-command-that-was-not-sent).

Queued jobs expose advisory scheduler evidence in `job-status --json` and the
acceptance envelope. `queue.position` follows durable acceptance order, while
`queue.blocking_jobs` contains bounded opaque job IDs and workspace labels.
Terminal or expired leases are reaped on the next admission.

A job whose supervisor could not be started ends `failed` with
`termination_reason: supervisor_launch_failed`. Its `result_json` holds
`launch_failure` with the stage, the exception class and the errno, also when the job
was queued first. It is not started again.

Synchronized-generation job execution remains fail closed unless an authoritative
sync gateway and controller adapter are composed. The local policy gate requires
the newest accepted generation, rejects recorded divergence, exposes managed source
as read-only, and allows source writes only in an isolated copy with declared
artifact output. The remote transport accepts this path only from an injected
generation authority and requires an exact generation/projection receipt; it never
falls back to deploy-before-job for a synchronized request. The public CLI does not
accept hidden relationship or source-policy claims from callers. Jobs without sync
fields keep the existing deploy-before-job path unchanged.

Pending synchronized jobs use a durable launch-owner identity. Admission commits
that owner before supervisor launch, so concurrent status, cancel, and startup
reconciliation cannot launch or terminalize the same claim. Capacity contention
returns the claim to the replayable pending queue; a dead owner is interrupted and
releases its generation pin. A committed launch gets a bounded 30-second handoff
window for the detached supervisor to publish its durable process identity before a
dead claimant is treated as abandoned. Synchronized matrix submission stays refused until an
equivalent batch authority can prove every child projection.

Likewise, a remote WordPress unit or integration run with two or more repeated
`--workspace` labels becomes one durable matrix parent with an isolated test
leaf for each named workspace.

Remote CI safe mode neutralizes known deployment/release/publish operations and
blocks unknown external mutation actions before deployment. CI secrets must be
explicitly named in `ci_secrets`; environment-backed `SANDBOX_CI_SECRET_*`
values additionally require `ci_secret_allowlist`.

## Declared test plans

Projects may declare `runtime.testPlans` with explicit argv, stable step IDs,
dependencies, optional artifact paths, and `parallelSafe` steps. Submit one as
a durable parent with independently inspectable isolated children:

```sh
./sb test matrix --remote NAME --plan verify --timeout 1800 --json
```

Steps serialize unless `parallelSafe: true`; declared `needs` and `maxParallel`
become durable child dependencies. Sandbox never discovers package scripts or
test commands automatically.

A step's `artifacts` are project-relative paths that Sandbox keeps byte for byte
however the step ends. Use them to fetch an image, archive or other file from a
job, because `job-output` can remove parts of base64 text. For example, in
`sandbox.config.json`:

```json
{"runtime": {"testPlans": {"fetch": {"steps": [
  {"id": "file", "argv": ["sh", "-c", "make-report > report.pdf"],
   "artifacts": ["report.pdf"]}
]}}}}
```

```sh
./sb test matrix --remote NAME --plan fetch --json   # children[].job_id is CHILD
./sb job-artifacts CHILD --remote NAME --json
./sb job-artifact-get CHILD ARTIFACT --remote NAME --output-file report.pdf
```

`--output-file` reads the full artifact in bounded pages and verifies the
retained size and SHA-256 before atomically replacing the destination with an
owner-only file. A failed transfer preserves an existing destination. For
remote downloads, `--max-bytes` controls page size up to 512 KiB per page.

The verified file download keeps encoded pages inside the transfer path and
writes artifact bytes only to the destination file. Artifact metadata and
inline remote reads continue through the usual response redaction, and
`job-output` continues to redact retained logs.

A job that fails, times out, is cancelled or is interrupted keeps its declared files
too, under the same limits and cleanup. Its exit code, lifecycle and reason do not
change. `job-artifacts` lists every declared path once the job has ended. `status` is
`available`, `expired` (cleanup removed it), `missing` (the job did not make it) or
`not_collected` (a limit, a full disk or a lost supervisor), and `reason` says why.
`job-artifact-get` refuses the last three with `artifact_unavailable` and the reason.
Plain `job-status`, and `next_step` of a wait on a failed job, print the command that
lists the files. For a local job that includes one that ended before it was launched; for a
remote job the command appears once the job has recorded at least one declared file. A command that exits 0 without making a declared file still fails its job.
When the supervisor is lost, the job stays active, with its workspace, until its files are
copied; a second status read or reconcile meanwhile leaves it as it is.

A credential in a declared path shows as `[REDACTED]` in `declared_path`, `display_name` and
`reason`, for every job. Fetch such a file by its artifact ID.

Artifact bytes are not redacted, so do not declare a file that holds secrets. A file
left in the same directory by an earlier run is kept as if this run had made it.

## Health and recovery

Status separates lifecycle from health. A quiet process is not failed; suspected
stall, supervisor-unresponsive, process-missing, orphaned, and unreachable states
include the evidence used for classification. Stall warnings do not cancel a job
unless the submission explicitly opts into cancellation-on-stall.

When a child exits with POSIX `SIGKILL` (`-9` or shell status `137`), the durable
record uses `termination_reason=process_killed` instead of the generic
`exit_nonzero`. This is intentionally not labelled OOM: distinguishing a kernel/
container OOM from an operator or runtime kill still requires independent host or
cgroup evidence.

### After a host restart or supervisor failure

The remote service reconciles about every 20 seconds, and so does every job command.
To run it by hand:

```sh
./sb job-reconcile --json
```

Reconciliation verifies the recorded boot/PID/start identity. A missing or
mismatched supervisor becomes `interrupted`, never `succeeded`, and its partial
output remains available. Expired workspace and capacity leases are released;
active jobs with a matching supervisor are left untouched.

A job left `cancelling` by an uncertain stop (`supervisor_stop_uncertain`) is settled
the same way, once nothing recorded for it can still run. Either the host has a new
boot ID, or on the same boot its process group is empty and its supervisor, its child
and every recorded descendant are gone. The job then gets a
`supervisor_stop_resolved` event with that evidence, ends `interrupted` with its
original `termination_reason`, and frees its slot, workspace lease and instance lock.
A WordPress exec job is settled only after a restart, because its container can
outlive its processes. A live or reused PID, or a missing record, keeps it `cancelling` and is checked again
on the next pass. The result keeps `owned_work_stopped: false`, so this alone never
hands over a [hosting target lease](remote-hosting.md#taking-over-an-ended-jobs-lease)
the job still holds.

An unstarted CI job expires six hours after acceptance. Other accepted or
queued jobs use their execution deadline plus a 24-hour grace period.
Expiration records `interrupted` with `termination_reason=queue_expired`.
`sb ci run` caps each execution timeout at six hours. A durable CI job's
supervisor also counts queue time against the six-hour deadline. A matrix still
listed as active after six hours is reconciled from its terminal children.
An empty matrix is interrupted. A matrix with an active child keeps its
status and ownership. Active rows are scanned separately from finished rows.

### A stuck remote source lock

Publishing a project's source to a remote's shared checkout takes a lock directory beside
its `deploy-src` checkout. Single jobs on a remote with `job.staged-source.v1` do not take it. While another start of the project copies its source, a new one
is refused with `remote_materialization_busy` and `retryable: true`, and the message says
to start it again in about 15 seconds. Nothing was accepted.

When the server's disk is full, the refusal is `remote_disk_full` and the message says so.
Nothing was copied and no lock is left behind: free some space, then start again. A copy that
fails halfway on a full disk also names the disk in its error.

When the SSH session of a sync is lost (a timeout), its
completion is unknown and the lock stays, so every later `job-start` for that project
gets `remote source materialization lock is busy`. The controller records that
operation id under `$SANDBOX_HOME/runtime/remote-materialization/pending.json`.
A sync whose source measure fails on the remote (an unreadable, changing or unsupported
entry under the target) is not unknown: the coordinator completes its receipt with a
nonzero exit, the sync fails with `could not measure the remote source content`, and
the lock is released.

The next `job-start` for the same project inspects the recorded operation's remote
receipt first. When the receipt says `idle` or `complete` (written only after every
process the sync started has ended), it releases that lock and continues. Anything
else, including an original sync still running, stays busy. Any later sync of that path
from this controller does the same, including `host stack` and `host apply`. Each lock call allows 30 seconds
for its SSH round trip (it was 10, and a slow tailnet hop lost the release of a finished
sync). A server-CLI command refused by a busy lock reports `server_cli_source_busy`
(`acceptance: not_accepted`, `source_busy: true`) when Sandbox generated its request id;
with your own `--request-id` the code is the same and `acceptance` is `unknown`, see
[below](#a-server-cli-command-that-was-not-sent). Any other failure while publishing the source (the working directory is not a git checkout, the remote's Docker network capacity or storage floor refuses it) also happens before submission: with a generated request id it reports `acceptance: not_accepted` with its own code (an admission refusal's redacted envelope under `detail`, otherwise `server_cli_source_unavailable`). Two
checkouts with the same deployment name share one `deploy-src/<name>` tree and
lock. Compose linked worktrees default to the primary checkout's name. Set
`"deploySlug"` in `sandbox.config.json` to pin a legacy worktree binding or
select a distinct deploy tree. [Remote deploy path](sandbox-config-reference.md#remote-deploy-path-deployslug)

To inspect or reconcile materialization by hand:

```sh
./sb remote materialization inspect   team-dev --project-dir . [--operation-id OP]
./sb remote materialization reconcile team-dev --project-dir . [--operation-id OP]
```

`--operation-id` defaults to the one this controller recorded for the project's own
deploy path, never another project whose path merely starts the same. An explicit id
names its operation: the path it was recorded under (a preview or host target), else
the project's deploy path. The sync's own error names it too. `reconcile` inspects
first and releases only an `idle` or `complete` receipt. It never reruns the sync or
removes the lock otherwise. A `complete` receipt means no process of that step still
runs, not that the whole sync finished, so the tree may be half written: run the next
sync (any job-start or apply re-materializes first). Once a sync takes the lock, a
stale record for that path is dropped.

### A server CLI command that was not sent

`sb host ...`, `sb preview ...` and `sb secrets source-info|inspect --remote` on a joined
remote send one job. When a step before the send fails, the reply names that step's cause,
has `submitted: false`, and never uses `server_cli_acceptance_unknown`:

| `code` | Cause |
|---|---|
| `server_cli_request_id_invalid` | `--request-id` is not 1 to 64 letters, digits, `.`, `_`, `:` or `-`. Nothing was read from the remote. `sb secrets` says `remote_metadata_request_invalid`. The refused id is never shown, only its length. |
| `server_cli_request_invalid` | the command cannot run as a server job |
| the error's own code, such as `remote_budget_exhausted` | the server's identity or contract could not be read |
| `server_cli_execution_unavailable` | the same without an own code, a remote without the needed contract, or a local step that failed; `error` says which. When a local command such as Git failed or timed out, it names the step and the exit status or limit, never the command's arguments |
| `server_cli_source_unavailable`, `server_cli_source_busy`, `remote_branch_diverged` | the source could not be published |

`acceptance` is `not_accepted` when Sandbox made the request id: run the command again. With
your own id a local mistake, or a failure to read the server or publish the source, reports
`acceptance: unknown`, because an earlier attempt with that id may have been accepted. The
exceptions are refusals of a missing server contract, of credential options and of another
owner's stack. Correct the cause and repeat the identical command with the request id you
gave the first time: the server returns the first job and never runs it twice. This holds only
for an identical invocation with an originally supplied `--request-id`. Any other option, a
changed source, or an id added later makes a different submission.

`server_cli_acceptance_unknown` means the job was sent and no valid receipt came back. Its
`error` includes what the server or SSH answered. Inspect the request before you use a new id.

Do not pass `--timeout` to these host commands, except `host exec`. The server accepts the job
and its command then refuses the option. With `--wait` the failed result has a `hint` that says so.

## Cancellation, retry, and cleanup

`job-cancel` sends a verified graceful signal first; `--force` uses the verified
owned process group. Cancelling a matrix or CI parent cancels every child that is
still active, even when the parent itself is already terminal. Startup
reconciliation never expires or interrupts a non-terminal parent, since its state
comes from its children. A parent that an older runtime recorded as terminal
while a child kept running reports `health: orphaned` and lists the running
children in `active_children`; `job-cancel <parent>` stops them. `job-retry` creates a linked attempt and does not mutate the
original result. Retry reads a bounded canonical submission snapshot, preserving
artifact declarations, compatibility/dependency/failure policy, cleanup policy,
environment key names, source/workspace/deadline/output settings, and parent context.
Legacy rows fall back only to safely persisted fields. Standalone retries remain
parentless; CI children retain their actual parent and appear under parent
`retry_attempts`, outside frozen original aggregate membership. Aggregate-parent retry
fails `aggregate_retry_unsupported` until scoped graph retry exists. Failed reusable
workspaces are retained by default. Reset and destroy are explicit and refuse active
workspace leases.

A container that a job starts with `docker run` belongs to the Docker daemon, so a
cancel or a deadline does not stop it. Label it with the job's ID and Sandbox removes
it when the job ends, however it ends:

```sh
./sb job-start --remote NAME -- sh -c \
  'docker run --rm --label "sandbox.job.cleanup=$SANDBOX_DURABLE_JOB_ID" node:22 npm test'
```

`sb job-reconcile` removes the ones a lost supervisor left. Containers without this
label are never touched. `sb ci run` needs no label: its containers go with the job.

Remote CI uses the built-in `ci` execution profile when no project/workspace profile
is declared; that profile requests `ephemeral` cleanup for its isolated cells. After
the job has a durable terminal row and complete retained output/artifact evidence, the
supervisor may release only an exact indexed `workspace_id` backed by a controller-run
CI materialization receipt whose immutable digest was stored with acceptance. A fresh
check must prove no live recorded child/supervisor, residual child process group,
owned child cgroup, container mount, host mountpoint or bind source, resource binding,
lease, or other active job. The exact filesystem identity is moved into a private
owner-only cleanup root and emptied through its continuously open directory descriptor.
Before recording cleanup authority, the controller opens the materialized checkout
root without following symlinks, verifies that it is owned by the current user, and
normalizes its mode to `0700`; this also covers a pre-existing checkout reused by
materialization. The broker resolves the metadata directory recorded in the
workspace file against its pinned root, so equivalent platform path aliases still
refer to the same owned directory.
Linux remotes can enable final removal with the protected, owner-scoped cleanup broker:

```sh
./sb remote service cleanup-broker scaleway-sandbox --plan --json
./sb remote service cleanup-broker scaleway-sandbox --confirm --json
```

The installed helper is root-owned and pinned to the exact deploy, workspace-metadata,
and CI-artifact roots. The installer also creates a root-owned, mode-0700
`operations/` directory beside quarantine state. Before moving a checkout, the
controller stores an immutable cleanup intent with a fresh cleanup ID, job/workspace
authority, checkout and wrapper identities, metadata identities/content digest, and
pinned-root identities. The broker stores its own root-owned, mode-0600 journal under
that operations directory and serializes every transition. Checkout and metadata have
independent `prepared`, `quarantined`, `removing`, and `removed` phases; metadata tracks
its file and directory separately. Recovery follows the journal's deterministic target
and verifies the wrapper plus its exact `owned` child inode. A prepared operation whose
protected object is absent refuses; only a durably armed `removing` phase can treat an
absent target as completed deletion. Retries do not infer success from missing paths or
reread original metadata after the intent is durable.

Only after both broker phases are removed does the controller mark the workspace
destroyed and acknowledge the broker receipt. The broker then compacts the active
journal to a terminal tombstone that prevents cleanup-ID reuse. Tombstones do not
expire in this protocol. The retained quota is capped at 512 IDs and 32 MiB; when it is
full, new cleanup IDs are refused while existing IDs can finish. Operators must plan
for this limit rather than deleting journal files or quarantine contents by hand.
Cleanup success means the exact checkout and workspace metadata were removed, the
controller marked that workspace destroyed, and the matching receipt was acknowledged;
it is not proof that a remote broker installation or unrelated storage object was
recovered. Separate owned-storage cleanup still uses its own authority and recovery
rules. An interruption inside that manager's quarantine step is not repaired by this
broker journal and remains indeterminate until its own recovery path succeeds.
Owned-storage cleanup retries use stable request evidence, recheck canonical
selection/lease references, and serialize filesystem effects across processes.
Symlink descendants are unlinked as no-follow leaf entries; ambiguous journal or
filesystem states remain retained for operator review.

This protocol cannot reconstruct historical failures that have no durable controller
intent and broker journal. An older no-journal quarantine is not adopted by scanning
for a matching inode; absent historical evidence remains refused. Existing root
permissions are preserved; owner-only workspace leaves and inode checks bound each
operation. Installation refuses when those roots and `/var/lib` do not share a filesystem,
because atomic quarantine moves cannot cross filesystem boundaries. The service runtime
must first match the current committed CLI revision; install
that source with the normal protected service migration when needed. Unsupported platforms
retain and report cleanup failure. If a broker install is interrupted, inspect service
status and the broker capability before retrying; do not remove its retained quarantine
manually. Workspace validation/materialization and durable job acceptance hold the same
controller lock as terminal deletion, so a new accept cannot commit after the final
active-job check. The same seam covers
`supervisor_launch_failed`. Retry restores from one retained archive capped at 512 MiB
for both apparent input and compressed output, 100,000 entries, and a 1 GiB post-write
free-space reserve; it does not accumulate a new archive per
attempt. The ownership projection reports its retained byte count, and explicit/age or
pressure cleanup requests retirement of the exact digest-verified archive. Restore hashes,
sizes, and extracts one open archive identity. Where identity-bound removal is unavailable,
retirement fails closed without unlinking or marking the archive retired. Retirement records
its attempt while the archive is present. If the archive is removed but recording
that fails, the result still lists it and the job stays `retained`; a later cleanup
records the retirement once the registry accepts the write. An archive missing with
no recorded attempt keeps refusing, because an unmounted volume looks the same, and
it needs an operator's review. A path
replacement fails closed and a failed restore removes staging without publishing a checkout.
Generic jobs, reusable/index/legacy
workspaces, `retain`, failed `on-success`, missing authority, unknown observations,
ownership drift, and unsafe paths all prevent deletion. Cleanup failure is separate
from lifecycle, exit code, result, logs, metrics, and artifacts. This is local candidate
behavior until the open remote and measured-reclamation gates in Spec 032 pass.

`job-cleanup` is terminal-only and reports which logs/artifacts were removed.
Cleanup failure (such as workspace release errors or release exceptions) reports
`ok: false` truthfully, while valid policy retention (such as intentional workspace retention where the release result is `ok: true`) remains `ok: true` with cleanup state `retained`. Direct cleanup retires the CI materialization before removing any file, so a retirement failure raises fail-closed with nothing removed, while `retention_sweep` handles candidate retirement and cleanup failures at the per-row boundary to preserve an `ok: false` structured outcome without aborting the sweep page; a retirement or materialization-check failure removes nothing and reports `cleanup_state: retained` with `removed: []`. Any later failure (a workspace release, a file removal, a registry update, or a materialization check after files were removed) reports `ok: false` and `cleanup_state: retained`; `removed` then lists every kind whose removal started, including one a failure left partly removed. Both `job-cleanup` and `job-retention` print an `ok: false` envelope and still exit 0, so local callers must read `ok`; the remote control transport parses the envelope and raises on `ok: false`. For scheduled/maintenance cleanup, apply the configured age explicitly with
`./sb job-retention --retention-days 7 --json`; CI uses a three-day maximum
and respects shorter requested retention. Cleanup removes terminal output,
metrics, declared artifacts, and retained CI rematerialization archives, then records
`cleanup_state` in the registry. Removing a job's output also deletes its per-chunk
`output` rows from the registry's `job_events` (they index only the removed files);
the newest event of the job stays, and every other event kind is kept. Job rows
themselves are never deleted, so the registry still grows with history (about
7.5 KB a job). Job evidence reads, including nested-apply admission, read only the
pages of the rows they need, so that growth does not make them refuse. Until
2026-12 they copied the whole database into memory and refused above a cap (32 MiB,
then 256 MiB); every nested apply then failed admission. If admission still cannot
read its own job's record before its deadline, it refuses with
`recovery_job_evidence_unavailable`, not `recovery_context_invalid`. The host also runs
this sweep by default, after each slot release on the host's own registry and on the
admission tick. Each pass examines at most 10 candidates and cleans CI jobs finished
more than three days ago and other jobs finished more than seven days ago. Both paths
use the rules, full cleanup and bookmark of `job-retention`; policy-retained CI rows
are looked at again, so the scan budget keeps one pass short. A host nobody runs
`job-retention` on therefore still catches up. After each release the host also prunes, at most 10 at a
time, the output rows of terminal jobs whose logs an earlier cleanup removed before this
pruning existed. Freed pages are reused but the file does not shrink; reclaiming space
needs a `VACUUM` while no job runs. Candidate selection reaches noncompleted terminal
jobs with a present `finished_at` timestamp (jobs without `finished_at` are excluded), ensuring unindexed output directories on disk can be reclaimed. Candidates are
ordered oldest finished first. No-op candidates, including completed CI rows with
authority records, still consume the bounded scan budget. When `truncated` is true,
scheduled and manual callers must pass the returned `cursor` to the next invocation:
`./sb job-retention --retention-days 7 --cursor <returned_cursor> --json`.
Keep the same retention options and continue until `truncated` is false (the opaque
job ID cursor intentionally does not enforce policy options across calls; maintaining matching options is a caller responsibility). A call without
`--cursor` starts from the beginning; repeated cursorless calls restart from the beginning and do not advance past a
no-op prefix. The envelope explicitly returns `"ok"`
(truthfully reflecting whether all attempted candidate cleanups succeeded), `"cursor"`
(string or null), `"limit"` (integer), and `"truncated"` (boolean) to support
deterministic cross-process continuation (control protocol 22; includes additive read shape verification on cleanup state kind and sweep candidate outcomes).
If the host is below its configured free-disk reserve, use
`./sb job-retention --storage-pressure --json`; only the oldest terminal jobs
are reclaimed until pressure clears. Active jobs and retained failed workspaces
remain protected. Output writes fail explicitly as `storage_pressure` if the
reserve is crossed, never as a false successful test.
Artifact collection rejects symlinks, devices, sockets, FIFOs, path escapes, and
per-job count/size limits. Files that grow, shrink, change identity, or cross a live byte
limit during collection are listed as `not_collected` rather than kept with a misleading hash. Literal directories
become sorted deterministic tar archives with normalized metadata. Retrieve artifacts by immutable ID with
`./sb job-artifacts JOB --json` and `./sb job-artifact-get JOB ARTIFACT --output-file PATH`.
CLI file retrieval downloads every bounded chunk to a same-directory temporary file,
validates total size and SHA-256, then atomically publishes it; MCP returns one bounded
chunk with next-offset metadata. Offset must be non-negative and page size 1..1 MiB.
Cleanup removes the authoritative `metrics.jsonl`, retains audit rows, marks
removed output and metrics unavailable, and marks artifacts expired. Use
`sb job-metrics JOB --json` locally or with `--remote NAME`. A successful read
returns `ok: true` and `samples`. If the retained samples are unavailable,
the CLI exits 1 with `code: metrics_unavailable`, an empty `samples` array
and `reason` set to `missing`, `expired` or `unreadable`. Before the first sample
of an active job, the reason is `pending` and `retryable` is true. An unknown job
returns `job_not_found`. Transport failures carry their own error codes. Use
Sandbox cleanup commands so the registry and lease store stay authoritative.

## Remote CI

`ci run --remote NAME` preflights the workflow, deploys the exact working tree
once, creates deterministic per-label workspace copies from that deployed tree,
and returns a durable parent ID with isolated child jobs for selected matrix
cells. Inspect the parent for aggregate counts and each child for output,
deadline, artifacts, and cleanup. Known compatibility differences must be
accepted by exact ID; safe mode neutralizes deployment/release/publish side effects
by default and records each semantic difference in the child result. Upload-artifact
preflight requires literal relative paths and `if-no-files-found: error`; patterns,
expressions, and unsupported options block before execution. Terminal parent
status persists a normalized result capped at 256 KiB containing aggregate counts and
bounded original-child references. Full current artifact/difference/output/cleanup detail
remains in frozen `children`; retries are separate in `retry_attempts`. Existing
`aggregate`, `children`, and `result_json` keys remain. MCP `ci_run` accepts both local `cells`
reports and remote durable `parent_job_id`/`children` reports. Use `--local` when
deliberately choosing the local `act` path.
