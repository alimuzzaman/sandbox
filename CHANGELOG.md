# Changelog

All notable changes to Sandbox are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Operations
- A job command that looks like it holds a credential is refused with the code `credential_like_argv`, locally and for a remote. Before, `sb job-start --local` ended with an internal error, and `--remote` reported a transport error that could be retried. What is refused is unchanged. A local job is checked before its program is looked up, so the error no longer shows a credential in the program name, and a local matrix is checked before anything is recorded.
- `sb remote service migrate` no longer refuses a checkout in which only `.specify/feature.json` changed. The upload is still the exact commit.
- `sb host exec`, `sb host stack up` and the other `sb host` commands that run on a joined server work again when this controller is newer than the installed runtime and nothing those commands send has changed since. Controller protocol 41 with runtime protocol 40 is such a pair. The whole command is checked: an option the older runtime does not know is refused by name before your source is uploaded. Other combinations are refused as before. See [decision 0030](docs/decisions/0030-server-cli-protocol-minimum.md).
- A refusal because of the remote runtime says which side is older, gives the runtime revision and control protocol of both, and names one command. An older checkout is told to update itself, not to migrate. This covers hosted commands, `sb wp --remote` and `sb resources routine --enable` in strict mode.
- `sb remote service status` and a migrate plan work on a joined remote whose installed runtime does not serve this controller. Before, the status read failed with the mismatch it should report. The text output now shows the mismatch and both revisions, not only `observed`.
- An `sb host` option that belongs to another action, such as `--inbox` outside `sb host share` or `--local-images` outside `sb host apply`, is refused before anything is sent to a joined server. The same holds for an action's second word given to another action (`sb host apply build-local`), `--all` where only `sb host validate` takes it, `recover`, `retire-delivery` or `destroy` without a target, and a `stack` action without its `--plan` or `--confirm`, `--template` or `--name`. Before, the server refused them after the source upload. The texts and codes are the same. What the server checks after it has read the manifest is still refused there, for example `retire-delivery` without `--original-request-id`.
- `sb host` commands that become a job on a joined server or with `--here` refuse `--timeout 0`. Before, they used the default limit.
- `sb host apply --timeout SECONDS` works on a joined server and with `--here`: it sets the limit of the job. Before, the server also received the option and refused it after the source upload.
- `sb host plan` and `sb host apply` say why the server's identity could not be read (`target_identity_error`), not only `recovery_target_identity_unavailable`.
- A runtime upload refused because the Sandbox checkout is dirty lists the changed files.
- `sb apply` starts a wholly stopped instance itself instead of asking for `sb up` first, when its database volume is still there. When the start fails, `sb apply` and `sb ensure` quote the start error and name the command to rerun. A web tier that runs without its database is still refused.
- `sb apply` links the declared plugins and themes before it judges a web tier that runs but answers with an error, so a change that repairs the site is no longer rolled back. While the site answers with an error, `sb apply` refuses to replace a real plugin or theme folder that has files with a link, because a rollback could not bring them back; it names the folders. The same goes for project files that a mapping inside another mapping would replace. `sb apply` no longer writes its list of local plugin sources into a project file that a mapping links to that place, and no longer deletes a file that arrives in a folder it just made. A mapping whose source an outer mapping already shows is left alone; `sb apply` deleted that source and replaced it with a link to itself. A failure names the kind, class, file and line of the last PHP fatal error, and the `sb logs` command that shows its text. A rollback also restores the plugin, theme and mapping links that apply changed, also a link that a mapping inside another mapping made in a project folder. It is reported as `succeeded` only when those links are back and the web services run, also for a site that was already broken; otherwise the error says `rollback=incomplete` (before: `rollback=failed`) and names what is not restored.
- `sb ensure` finishes a first start that was interrupted: it creates the declared database and user if they are missing, and removes a multisite marker that has no network tables. Existing data is never replaced. If the database cannot be created, the error is `instance_database_unavailable` with the cause and the log command.
- `instance_mount_drift` says that `sb apply` removes an undeclared mount, and that adding the path to `plugins` keeps it.
- Parallel `sb` commands no longer delete the Compose file of an instance that was just created. `sb up` renders a missing file again, and tries each kind of recovery at most once.
- A generic Compose service that misses its health deadline is reported with its state, its exit code and the `sb logs` command, also when its log is empty. The instance is registered as `pending`, also if it was `ready` before, so it can be inspected, deleted or continued.
- An unpinned install no longer prints WP-CLI's "Failed to find WordPress version. Please cleanup files manually." warning, which needed no action. `sb wp` on an unfinished site names the `sb ensure` command that completes it. A wait for another project's instance start says so.
- `sb host apply` and `sb host preview` in a durable job limit the source push by the time the job has left when the push starts (at most 3600 seconds), and no longer always to 120 seconds. `sb deploy` in a job does the same unless `--deploy-timeout` is given. A timed-out push has the code `remote_push_timeout` and names the limit, what Git had sent and the option that raises the limit. A job with less than two seconds left (330 or less for a private target, whose route is closed first and may have to be opened again) sends nothing and fails with `remote_push_no_time_left`. A push that takes longer than 15 seconds reports its progress on stderr. See [docs/remote-hosting.md](docs/remote-hosting.md).
- Refusals of a checkout with uncommitted changes name up to five of the files and the way on. What is accepted is unchanged. `sb ci preflight --remote` refuses a folder without Git with `source_not_git_checkout`, as the run does; before, it called the folder compatible. See [docs/remote-job-runtime.md](docs/remote-job-runtime.md#source-checkout-shape).
- A remote job submission whose answer was lost no longer has to be looked up by hand when `job-start` made its request ID. `sb` asks the same server once, read-only, for the job with that ID. If its request digest and server project folder match what was sent, it is not a retry, and the server has queued or started it, you get its receipt with `receipt_recovered: true`. Otherwise the acceptance stays `unknown`, also with your own `--request-id`, because an earlier submission may have used that ID. The error then names a matching job in `detail.recorded_job_id`, and the `sb job-list` command to run (`detail.lookup_cmd` with `--json`). Nothing is submitted twice. Remotes need no update. See [docs/remote-job-runtime.md](docs/remote-job-runtime.md#when-the-answer-to-a-submission-is-lost).
- A failed status read no longer ends a wait. `job-status --wait`, `job-start --wait`, `exec --remote` and `test --remote --wait` keep reading until their limit, then exit 75 with the command that continues the wait. An unknown job, an unknown remote or a refused login still ends the wait early, also when `test --remote --wait` or `job-output --follow` already showed output.
- The Tauri desktop proxy reads and discards an oversized upload, up to 16 MiB, before it answers. The client now receives the 413 response instead of a connection reset. The macOS CI check works with old and new versions of `lipo`.
- `sb host apply` closes its own delivery as `failed` when it is refused after admission and before it changes anything, for example by the front-door or wildcard preflight. The next apply is admitted without `sb host retire-delivery`. A failure after a possible change still blocks the next apply. Retiring the same request again exits 0 with `already_retired: true`. If the first retire could not finish its host state cleanup, the second one finishes it, or exits 1 with `host_state_cleanup: pending` and the command to run. See [docs/delivery-outcomes.md](docs/delivery-outcomes.md#retiring-an-attempt-that-left-no-evidence).
- When the source upload of `sb host apply` fails or times out (`remote_push_timeout`), or the server has too little free disk space, the next apply works without `sb host retire-delivery`. The upload adds only Git objects and a ref, so the delivery closes as `failed` at stage `source`, and the error says that nothing changed on the site and that a new apply is allowed. A private target gets its old route back first, and the reserved disk space is released. The delivery still stays open when the outcome is not proven: a killed job, a claimed shared zone, a route that could not be put back, or a site that was public until this apply. On a joined server, the upload no longer changes files of the running site before the apply's own reset. See [decision 0032](docs/decisions/0032-close-apply-failed-before-reset.md).
- `sb host plan` exits 1 with `ok: false` and lists `blockers` when `sb host apply` would certainly refuse: the remote has no public IPv4 address, or a `cloudflare.dns: wildcard` target cannot use the shared certificate (`cause` says why, without any configured value). On a joined remote, read the blockers of `sb host plan --name` with `--json` or in the job's output: the text summary reports only the failed job and the end of its log. `retire-failed.sh` now waits for the server job of a joined remote and exits 75 when the retirement is not confirmed; `deploy-project.sh --clear-fence` then exits 75 too and does not apply again. A plan without a blocker is unchanged. See [docs/remote-hosting.md](docs/remote-hosting.md).
- An apply that stops at the readiness deadline names each service that is not ready, for example `renderer running/unhealthy; web running/no health check`. An edge failure says which check failed (`healthcheck path`, `root path` or `gate check path`), never the configured path.
- `sb ensure`, `sb apply` and `sb test` say why a declared plugin is unresolved. Each plugin gets a fixed code such as `vendor_missing`, `missing_dependency`, `requires_php` or `source_not_readable`, the reason and the fix. `--json` lists them under `error.plugins`. A plugin that failed only because another one stopped the batch is now retried alone, so a second `sb apply` is no longer needed for it. See [docs/sandbox-config-reference.md](docs/sandbox-config-reference.md#unresolved-declared-plugins).
- Concurrent first uses of `sb run` recognize the directory just initialized by a peer. Unmarked nonempty directories remain protected.
- On macOS Python builds without `waitid`, follow preparation observes process exit through kqueue and retains the process group until cleanup.
- Feedback list and count reads load only their command module. Help and parser errors still use the complete command catalog.
- Dashboard instance rows reuse action markup for running and stopped instances.
- Python fixtures avoid repeated discovery and stop local test servers promptly. The optional [suite profiler](tests/README.md#measure-suite-time) checks worker results against full discovery.
- WordPress deploys preserve configured plugin paths. Refreshed remote checkouts keep nested WordPress sources visible through stable read-only mounts. Apply once to an existing instance to replace its old nested mounts.
- The dashboard offers Workspace, Infrastructure and Native layouts, keyboard search and durable run history.
- Named remote status and diagnosis can read the server record from an unrelated checkout. Follow failures show the failed phase and the read-only recovery lookup.
- Compose worktrees share a deploy name. Pin an existing worktree deployment with `deploySlug`. New hosted Compose networks use assigned development ranges and refuse conflicting subnets while retaining the recorded grants.
- Control protocol 41 records the updated job and workspace contracts. Remote inbox sharing requires a server advertising `host.share-mail-here.v1`.
- Remote instance deletion accepts the full Compose workspace name printed by `ensure`. A dry run validates the name too.
- Job listings show the operation and time spent waiting and running. Missing metrics return a structured error. Remote readiness distinguishes the scheduler, stack and storage limits. Storage status reports when an older scan accounts for more than current disk usage.
- Hosted logs hide WordPress password prompts. Explicit installs explain when the source lacks a required lock file.
- Update remotes to control protocol 40 to use the new job responses.
- A job that fails, times out, is cancelled or is interrupted now keeps its declared artifacts, so `sb job-artifacts` and `sb job-artifact-get` work when they are needed most. Before, only a job that exited 0 kept them. A declared path that was not kept is listed as `missing` or `not_collected` with the reason, and the failure summary names the command that lists the files. A credential in a declared path shows as `[REDACTED]` in the list. An interrupted job keeps its workspace until its files are copied. The job's own result, the size limits and the cleanup are unchanged. Migrate a remote to get this for its jobs.
- `sb host apply` and `sb delivery inspect` name each check that keeps a delivery from being complete, with its state, what was observed, why, and one `next_command`. For a delivery that still runs on a joined remote, that command reads the job on that remote. Older records are explained too. An apply without a `pushed_commit_sha` variable now says that this is the reason. See [docs/delivery-outcomes.md](docs/delivery-outcomes.md#open-checks).
- `sb job-cancel --force`, a deadline or a stall stop on macOS no longer ends a job as `failed` with `supervisor_error` when its processes exit just before the stop signal. The job ends as `cancelled` or `timed_out`.
- `sb remote docker-pool --recover-interrupted` recognises running containers. Before, it compared short with full container IDs, started containers that already ran and reported them as missing.
- Storing job output, and finding a cursor or tail in it, no longer slows down with the square of the number of output chunks. The job writer keeps its counts and hashes between writes, and `job-output` seeks to its cursor or tail instead of reading the whole index. Files, cursors and pages are unchanged, so logs of older jobs stay readable. Each page still lists the stream's 1 MiB segment files once, so paging through a very large log grows with pages times segments.
- A failing command no longer ends in a Python traceback. With `--json` it prints one object with `error.code` and `error.message`, otherwise one `error:` line. An unexpected failure is `internal_error` and names a private file with the traceback, under `$SANDBOX_HOME/tracebacks`; `SANDBOX_DEBUG=1` prints the traceback instead. Neither contains the arguments of a child command that failed. See [docs/cli-first-operation.md](docs/cli-first-operation.md#errors).
- These failures have their own code and next step: a wrong `--config-file`, a project outside the allowed roots, an unknown job or artifact, an uncommitted symlink or oversized change, a failed push, an unusable remote home, a rejected host key, a failed or unknown source copy, a Tailscale SSH check, a supervisor that did not start, and an incomplete Sandbox copy.
- `sb storage authority` works again. SSH output that is not UTF-8 no longer fails the command.
- `sb instance delete`, `sb clean` and `sb cache clear` refuse with `confirmation_required` when stdin is closed.
- A job is refused before it is recorded when the disk is below the reserve of job storage, and a job command that is too long is refused before the upload. Migrate a remote to get the new answers from its jobs.

### Added
- `sb job-start --remote R --no-source -- COMMAND` runs a command on a server without uploading anything, for a command that needs no project files. `--project-dir` needs no Git then. It works with servers that are already installed. See [docs/remote-job-runtime.md](docs/remote-job-runtime.md#commands-that-need-no-project-files).
- `sb host exec -n` (`--no-stdin`) never reads stdin, like `ssh -n`, for a command that needs no input. `--stdin-wait SECONDS` (at most 30) waits longer for the first byte of a slow producer. `sb wp --remote R --stack S` takes both.
- `sb host follow kick --remote R --name STACK --wait` looks for new commits of a followed stack now, builds them and waits for the result: `applied`, `unchanged`, `failed` with the last log lines, or exit 75 while the build goes on. It joins a build that already runs. `--here` works on the server. Migrate a remote to use it. See [docs/remote-hosting.md](docs/remote-hosting.md#kick).
- `sb host follow add --ttl 30d` sets the time limit of the followed stack: every apply gives it that long again, and the next commit renews one that has expired.
- A repository can commit a `.sandbox-follow-paths` that names the paths its followers use. A commit that changes none of them no longer rebuilds their stacks. An expired stack is refused before it is built, not after.
- `sb run --remote R --php 8.3 -- <command>` runs a command on a server in a throwaway container with the current files, committed or not, waits for it and prints a short result: exit code, seconds, test counts and failed tests. `--step NAME=COMMAND` runs several side by side, `--install` installs Composer and npm packages when a lock file changed, `--with PATH` sends a second checkout and `--get PATH` brings files back. The run goes on when the connection drops, and `--wait`, `--log`, `--stop` and `--list` work on it later. See [docs/quick-run.md](docs/quick-run.md).
- Accepted job receipts name the command that waits for the job. `resume_cmd` waits up to 300 seconds, and `background_wait_cmd` waits as long as the job may run (at most 7200 seconds). `job-start`, `job-retry`, `job-matrix`, `exec --detach`, `test`, `test matrix`, `e2e`, `ci run` and `host` commands on a joined remote print both; plain output puts them on stderr.
- `sb host stack up`, `sb host stack down` and `sb host apply` accept `--wait`: wait up to 480 seconds for the job, print its result, and exit 1 when it failed or 75 when it is still running.
- A finished job has a digest of its log, at most 4 KB: the failed tests with their first error line, the last summary lines the test runner printed, the last error lines and the end of the log, all copied from it. `sb job-status` prints it, with or without `--wait`, and `--json` has it as `log_digest`. PHPUnit, Vitest, Python unittest, Node and Playwright output is recognised, also inside `sb ci run` results. `sb ci run --json` marks a cell whose output was cut with `output_cut`. Migrate a remote to get digests for its jobs.
- `sb host logs` works for a stack that only the server has on record, such as every stack on a joined remote, and `--service` reads one service.
- `sb guide --search mail` finds the local inbox and the mail a hosted stack caught.
- Hosted stack templates can declare `stack.facts` to show per-stack connections in the panel. Sandbox reads the named public values from the selected Git revision and shows them after a successful apply. When a URL's hostname matches one other stack on the panel, the stack page links to it.
- `sb notes` (`login`, `config`, `create`, `update`, `get`, `list`, `delete`, `sync`, `upload`, `share`) and `sb mockups` (`publish`, `update`, `list`, `get`, `pull`, `delete`, `share`) publish to an Agent Notes service from any shell, script, job or remote session, with no MCP client setup. The bearer token is held by the secrets broker (default `personal:SANDBOX_NOTES_TOKEN_<REMOTE>`) and used only inside a broker child process, so it never reaches argv, output, logs or config. `sb notes login` mints it through the service dashboard over tailnet trust, revoking an earlier token with the same name first. `sb notes sync DIR` publishes one note per markdown file, keeps a file-to-slug map in `DIR/.notes.json`, can be rerun and deletes nothing without `--prune`. A mockup is a folder with an `index.html`: stylesheets and scripts are inlined, images become note assets, and `pull` rebuilds the folder. `--remote` picks the service (default `notes.default_remote`) and every action takes `--json`. `login` and share-link creation refuse inside a durable job. See docs/agent-notes.md.
- Side-by-side runtime releases on remotes. `sb remote service migrate` builds each runtime revision in its own `$HOME/sandbox/releases/<rev>/`, with its own virtual environments and image staging helper, while the old service keeps serving. It then flips the `current` symlink and restarts the service, which takes about a second; `sb-src` stays as a compatibility link to `current`. The first install onto a plain `sb-src` converts it once, and that conversion can be rolled back. `sb remote service releases R` lists the releases. `sb remote service rollback R --plan|--confirm` flips `current` back to `previous` and restores that release's unit and receipts; running it again flips forward. Cleanup keeps `current`, `previous`, the newest 3, any release a live process uses and any release an unfinished job was admitted with. It also removes upload staging directories older than three hours. Controllers from before side-by-side releases cannot migrate a converted host. See docs/remote-hosting.md "Side-by-side releases".
- Remotes fetch the exact runtime commit themselves, anonymously over HTTPS from the GitHub origin, and verify it against the controller's archive digest. If the fetch fails they fall back to the upload, except on a timeout. Set `SANDBOX_RUNTIME_SOURCE_FETCH=0` to always upload.
- Zero-downtime stack applies (`deploy.strategy`, default `auto`). When a target is already serving, apply starts the new revision's stateless services beside it, health-checks them and moves the route there. It then recreates the base project and moves the route back. Stateful services stay single (`deploy.blue_green.shared`), and a service that mounts data must be listed in `deploy.blue_green.colored`. `in-place` restores the plain recreate; `blue-green` refuses instead of falling back. See docs/remote-hosting.md and docs/research/blue-green-stack-apply.md.
- `stack.mail_hostname` publishes a stack's Mailpit inbox as a tailnet-only name after every completed apply; it is never a public route. It is on by default: a stack with a `mailpit` port and no `mail_hostname` gets `mail-{slug}.<zone>`, the zone of its rendered `host.primary`; `mail_hostname: false` opts out. `stack down` and `stack reap --remote` remove it. `sb host tailnet-name ... --server-held` acts on the names a joined server holds, with the server's own authority.
- The panel's stack rows carry `page_path` (`/hosting/<remote>/<slug>`), and the controller row on a joined server shows as `this-server`.
- `sb ci run --output-limit N` keeps the last N characters of each cell's `output` (default 6000, unchanged; 0 keeps all of it; negative values are refused). It reaches `--async`, every remote durable child and the MCP `ci_run` tool (`output_limit`). A cell that times out now keeps the output it produced before the deadline. Remote children receive the flag only when it is not 6000, so remotes need a migrate before a non-default limit works there.
- `sb ci run --as-runner` runs each workflow job as GitHub's runner user instead of root.
- `sb ci run --local --secrets-stdin` reads `NAME=value` secrets for one run from stdin, so a caller can hand over a credential it minted for that run without a command line, environment variable or config file. They override `sandbox.local.yml`, need no allowlist entry and all reach `act`, `GITHUB_TOKEN` included (what `${{ github.token }}` reads). Refused with `--async` and with a remote target.
- `sb host follow add|status|pause|resume|remove|run-now|key --remote R --name STACK` keeps a stack on a joined remote running the heads of declared GitHub branches with no controller online. A `systemd --user` timer on the remote polls every 5 minutes; when a branch moves it starts one durable server CLI job that runs the declared prepare step and the normal `host stack up` plan and confirm, and records the outcome. A busy target (lease or active apply) is skipped and tried again on the next poll, also when it becomes busy during an attempt; a failed commit is not retried until a new commit or `run-now`; and a stack that was taken down or reaped pauses its follow, even mid-attempt. Clones are checked out on the tracked branch, and a stack's lifetime follows the tracked branch of the repository holding its template, so an overlay commit built on `dev` can be the hosted `dev` stack. Every refusal prints one JSON line and is audited, and one follow's error no longer stops the poll of the others. `add` generates one read-only deploy key per repository on the remote and prints only the public key. Every command is audited on the remote. Migrate remotes to use it.
- Queued durable jobs start oldest first across the host, whoever polls. A freed slot is offered to queued jobs when a job's supervisor finishes, on a status read or cancel, at the start of every job command, and every 20 seconds in the remote service. An older job blocked on its own workspace, a dependency or a sync generation does not hold up younger jobs, and `queue.position` counts only the jobs that start first. A status read never admits its own job ahead of an older one. The remote service also ends jobs whose supervisor is proved gone on that schedule.
- `jobs.scheduler` in a host's machine config sets its durable-job slot limit (`max_parallel`, 1-32, default 2) and free memory and disk floors (at least 512 MB and 2048 MB, the defaults). `sb job-policy [--remote R]` shows it and, with `--confirm`, writes it; the next admission uses it without a restart. `job-list` and `remote service diagnostics` report the limit and slots in use. Control protocol 23: remotes must be migrated to serve this controller.
- `healthcheck.deadline_seconds` (60-600, default 60) sets how long `sb host apply` waits for the health path.
- `cloudflare.external_dns` lists declared hostnames of a DNS-only hosted target whose DNS is managed outside Sandbox, such as a CNAME to a CDN edge that proxies back to the origin. `sb host apply` serves them (route, ACME certificate, health) but never creates, updates, adopts or deletes their DNS records or refuses their foreign CNAME, and `sb host destroy` leaves their records alone. Plan, validate, apply and destroy output name them. Entries must be declared route hostnames; wildcards, `proxied: true` and `share.private` are refused. Stack templates may use placeholders in the entries.
- `recovery data` has an `infisical` profile for the Infisical PostgreSQL database of a Sandbox compose instance. It works like `lenzora-dev`: the client is the source container's own PostgreSQL, so it takes no credential reference and `client_image_id` must equal `image_id`. A restore is an isolated drill that can be inspected, verified and reopened, and `--target-volume` is refused. Its backup IDs must be `infisical-YYYYMMDDTHHMMZ` (UTC), so its sets sort apart from Lenzora's on the shared Drive destination. Its slot is `{remote}-infisical`, so it registers beside Lenzora sources on the same remote. The set holds only the database; Infisical's `ENCRYPTION_KEY` is not in it. The remote helper changed, so migrate remotes before using the profile.
- `recovery plan --remote R` also lists the PostgreSQL containers of Sandbox compose instances (`sandbox-*` projects other than `sandbox-host-*`) in `managed_containers`, `mounts` and `container_bindings`. Recovery drill and reference containers are left out.
- A hosted site without a stack can declare `ports: {mailpit: <port>}` on its environment in `sandbox.hosting.yml`, the fixed loopback port its own Compose publishes. After the next `sb host apply`, its card on the `sb web` Stacks & sites page shows the Mailpit upstream and **Open inbox** under the same managed tailnet-name checks as a stack. Ports in Sandbox's target, side-load and login-gate ranges are refused. Two stacks, sites or instances claiming one Mailpit upstream on a server link none of them (`shared_port`), and a declared port does not link while any of the server's target records or its instance registry cannot be read (`claims_unverified`).

### Changed
- `sb resources status --remote R` starts with what uses the space, one line per group: Docker images, build cache, volumes, workspaces, deploy sources, hosted stacks, Miu folders and the rest. The sizes come from the scan the daily cleanup saves, with its age, and `unexplained` is what is left. `--deep` uses that scan for up to 36 hours instead of starting a new one that cannot finish. The server needs this release too.
- `sb host stack list --remote R` and `sb host follow status --remote R` answer faster: they load one command module, the stack list travels compressed, and the server reads its follow log once. The server needs this release too for the faster follow status.
- On a joined remote, `sb host exec` refuses after 5 seconds, not 30, when stdin is open but sends nothing, and names `-n`. Input that has started still has 30 seconds.
- On a joined remote, `sb host status --name STACK` and `sb host plan --name STACK` wait for their server job and print the answer instead of a job receipt. They exit 1 when the command failed and 75 when the job is still running after 480 seconds. Scripts: `--json` prints the command's own JSON with a `job_id` field, so a script that read the job id still works, but one that read other receipt fields, or expected an answer at once, must change.
- `sb host stack sweep` without `--owner` on a joined remote says that the server does not know your git name, and shows the `--owner` to pass. It does not send the name for you.
- `sb host` commands that run without a checkout no longer leave a workspace record on the server for good. It is removed with the job's logs, 7 days after the job ended. Migrate a remote to get this.
- `sb host tailnet-name list --server-held` waits for its server job and prints the names instead of a job receipt, inside a checkout too.
- `sb host status --remote R` with no target, in a folder with no `sandbox.hosting.yml`, lists everything recorded on the remote, like `--all`. This includes a checkout without a manifest, where it failed before.
- `sb job-status`, `job-output`, `job-list` and the other job reads on a joined remote take about half the time (1.5 s, was 3.3 s, at a 200 ms ping). They ask the remote's control service instead of logging in over SSH, and use SSH when it is older or does not answer. Run `sb remote service migrate` to get this.
- `sb host exec` on a joined remote is about twice as fast: `true` in a stack takes about 12 seconds instead of 25 at a 200 ms ping. The job reads its containers over Docker's socket instead of starting the Docker CLI 24 times, and the controller sends fewer commands and runs independent reads side by side. Migrate the remote to get the job's part. Older clients and remotes keep working.
- Two starts of one project on a joined remote can run at the same moment. `job-start`, `exec` and `test` build each workspace from a commit pushed for that start and the uncommitted files read with it, and no longer use the shared checkout or its lock. At a 200 ms ping a start sends 8 commands instead of 12 and takes about 12 seconds. Ignored files copied to the shared checkout with `sb deploy --include` do not reach these workspaces any more. Migrate the remote to get this; until then starts work as before. Control protocol 38; older clients and remotes keep working.
- Job commands no longer read the whole job registry each time. On a host with 65,000 finished jobs `sb job-status` went from 3 seconds to 1.1 and `sb job-start --local` from 3.3 to 1.4. The first job command after a remote is migrated adds three indexes to the registry, which took 1 second there.
- When another start of the same project is copying its source, the refusal `remote_materialization_busy` now says so, asks you to start again in about 15 seconds and has `retryable: true`. A lock left by a lost sync keeps `retryable: false`.
- Commands for a joined remote are faster: the short SSH, SCP and Git commands of one `sb` process share one connection instead of opening one each. No other process can use it, it closes when the process exits, and it takes no new command after two minutes. `sb job-start --remote R --wait` with a trivial job went from 35 to 13 seconds at a 200 ms ping, once the remote is migrated too.
- `sb host stack list --here` reads the host's own records instead of starting a job. The job waited in the queue behind other jobs, up to minutes on a busy host; the read takes under 2 seconds. Its result no longer has a `job_id`, and no job line is printed on stderr. Migrate a remote to get this there.
- `sb job-status`, `job-output`, `job-list`, `job-metrics`, `job-artifacts` and `job-artifact-get` are faster. With `--remote` they send one command to the remote instead of two. On the host itself they load only the job commands and no longer write Compose files, which took a read from 1.4 to 0.8 seconds on a loaded server.
- `sb` starts faster when the system Python has no PyYAML: it enters `.cli-venv` before it loads the CLI, not after. `sb guide` went from 0.75 to 0.41 seconds on a Mac. One command also parses each config file text once.
- `sb host follow status` reads the remote's follow store directly, with `--remote` and with `--here`. It starts no job and prints the follows instead of a receipt. With `--remote`, a reply that does not come from the registered owner is refused. A script that polled it made 9,766 of the 12,461 jobs one server ran in a week. The result of `--here` no longer has a `job_id`. Migrate a remote to stop the jobs there.
- `sb job-status --wait` waits 300 seconds by default instead of 20, and an explicit `--max-seconds` or `--wait-timeout` may be up to 7200. Long waits on a remote read its status less often.
- `sb job-start --help` and `sb ci run --help` show the common options. `--help-all` shows every option.
- `sb ci run` caps each `act` job container by default: `memory=3g` (swap included) and `cpus=2`, plus `cgroup-parent=ci.slice` on a host that installs `/etc/systemd/system/ci.slice`. A `--container-limit` key you give replaces only its own default. The defaults apply where `act` runs, so a remote needs a migrate before its runs get them.
- A runtime install no longer waits for 0 active jobs. Each job supervisor runs in its own `systemd --user` scope, and each job runs from the release that admitted it, so installs and rollbacks restart the service under running jobs, and the new service re-adopts them. The install gate refuses with `remote_jobs_active` only over a supervisor still in the service's cgroup; on a host not yet converted, it refuses over every accepted, running or cancelling job. `--ignore-job ID` overrides a refusal for one job, and `--json` exits 1 on a refusal. In the release layout the gate releases job admission right after its check, so an install pauses submissions only for its check. A rollback does not stop running jobs: cancel them if they must not finish on the old code.
- `sb host tailnet-name` waits only on the caddy, edge and docker-pool locks; durable jobs never block it. certbot's deploy hook reloads nginx under the edge lock.
- `sb host stack up` and `sb host apply` report timed phases: `[Sandbox] dispatch phase=…` on the controller, `[Sandbox] stack-up phase=…` and `[Sandbox] apply phase=…` in the server jobs, each with `elapsed=`. A joined dispatch resolves the remote's Sandbox home once instead of five times (41–51 s down to 32 s on xspeed-dev). The apply asks each Cloudflare zone once, skips records that already match, verifies routes in parallel, and counts certificate work toward the 20 s new-record DNS wait. See docs/research/stack-up-timing.md.

### Fixed
- A hosted environment can bind more than eight required secrets to Infisical items. The limit of eight is gone. Apply can redact at most 256 values and 1 MiB per environment, and a larger set now returns `hosting_secret_values_too_large` before a target is reserved.
- A command sent to a joined remote (`sb host`, `sb preview`, `sb secrets source-info|inspect`) that fails before its job is sent now names the cause and says `submitted: false`. It reported `server_cli_acceptance_unknown`, or only an exception type such as `(ConfigError)`. With your own `--request-id`, a failure on your machine reports `acceptance: unknown`, because an earlier attempt may have been accepted. An id over 64 characters is refused before any remote call and is not shown. When the job was sent and its receipt is missing, the error includes what the server answered. See [docs/remote-job-runtime.md](docs/remote-job-runtime.md#a-server-cli-command-that-was-not-sent).
- When a joined remote's job refuses `--timeout`, the result of `--wait` has a `hint` to leave the option out.
- When Git fails or times out before a command is sent to a joined remote, the error names the step and the limit and no longer shows Git's arguments.
- `sb host exec` on a joined remote says why it failed. A refusal names the step and cause (`step: identity`, `cause: remote_unreachable`) and the next command, instead of `Server exec is unavailable`. A read-only step that fails for a passing reason is tried once more; nothing is repeated after the request was sent. A lost receipt or result says that the command may have run and prints the commands that find the job and read its output.
- A `sb host exec` command stopped at `--timeout` reports `host_exec_timeout`, not `host_exec_capture_unavailable`. Migrate the remote to get this. A job that was stopped or cancelled ends the wait at once with its own code and still exits 1. Output that could not be written because its reader stopped is `host_exec_output_write_failed`, with the command's exit code.
- `host_exec_unknown_service` lists the running services, `remote_unknown` lists the registered remotes, and a usage refusal names the missing option. A plain target used outside its checkout asks for `--project-dir`, and a stack whose source repository moved names the repair command.
- Logs no longer lose ordinary text to credential redaction: counts, HTTP statuses and words such as `missing` after a token or secret name, `====` rulers and `===END file===` markers, base64 of binary files, branch names such as `task-fix-the-login-page`, and the lines around a URL that cannot be parsed (the rest of its own line stays hidden). Values after a password, cookie, PIN, private key or access key name stay hidden. Error messages, records, command arguments and identifiers are checked as before. `ensure` no longer fails with `config_error` when a Compose string holds `PASSWORD="$VAR"`. Update a remote to get this in its job logs.
- Credential redaction also hides the value after a quoted name (`{"token": "..."}`, `'password': '...'`, and the same inside an escaped JSON string), a quoted value in a URL query inside a JSON string, and an assignment on the line after `token=basic` or `Authorization: Bearer`. Only the value is replaced, and `null`, `true`, empty values, counters and names such as `token_count` stay readable. Command arguments with such a value are refused, for example `curl -d '{"password":"..."}'`. Update a remote to get this in its job logs.
- Mailpit inbox shares require the running gate to verify that its configured Mailpit service serves the inbox list under `/mail/` before issuing a link. If the check fails, the CLI and panel show the required webroot.
- `sb plugin-check` names the reason when its instance could not start, checks the instance given with `--instance` or `--label`, and removes the containers, networks and volumes of an earlier archive run that was killed.
- A full disk on a remote server is named (`remote_disk_full`) instead of being reported as a lock problem.
- `sb remote readiness` has a `jobs` row: it no longer looks ready when the server would refuse a job.
- `sb remote service diagnostics --processes` lists the biggest processes instead of the oldest ones, and reports an answer that breaks off as an unreachable server. Control calls send a `sandbox/<version>` User-Agent.
- The capability receipt of a Docker instance says that WordPress multisite is supported, as the guide does.
- `sb job-capabilities` says which option is wrong and which command to use for a server.
- After `sb host apply` moves a site to a server without IPv6, it deletes the AAAA record that the old server left. It does so only after the new site is verified, and only when Sandbox's saved data proves it created the record and nobody changed it since. Any other left-over A or AAAA record stays, with a warning. Before, IPv6 visitors kept reaching the old server.
- When the DNS record of a remote's control host is gone, `sb host apply` and `sb host plan` say so and name the host: `recovery_target_identity_unavailable: control host … does not resolve in DNS; restore its DNS-only A record to the origin`. The plan has the code `control_dns_record_missing`. They said only that the identity was not available.
- A new hostname no longer fails the edge check of `sb host apply` because this computer remembers that the name did not exist. The check then asks a public resolver (1.1.1.1, then 8.8.8.8) and connects to that address, with TLS still verified for the hostname. Before, a good new site was rolled back.
- `sb host apply` checks before its first change whether Cloudflare itself manages the DNS record of a declared hostname, such as the custom domain of a Worker. It then refuses with `dns_record_provider_managed` and names the hostnames; `sb host plan` lists them in `cloudflare.provider_managed`. It found out in the middle of the DNS changes.
- When `sb host apply` refuses to run a commit again because it cannot prove the running stack, it lists each check that did not match, with the expected and the seen value, for example `health: expected ready, got web running/starting`. `sb host status --json` keeps the list in `runtime.unproven_checks`.
- When image staging fails with `helper_failed`, Sandbox names the check that failed, such as `helper_digest`, `docker_info` or `cgroup_not_empty`. `sb host image provision` has it in `detail` and `sb host stage` prints it on stderr. It never prints what the server answered.
- `sb host apply` and `sb host retire-delivery` name the fields behind a `binding_mismatch`, for example `(differs: registered_host_digest)`, and list them in `detail.differs` with `--json`. They never print the values. The refusal gave only the code.
- `sb host apply` of a site with Basic Auth repeats the check with the login for as long as the check without it, 30 times with 10 seconds between them. It stops after three equal answers from the site itself, such as a wrong password. It asked once, so one Cloudflare address that was not ready yet (HTTP 530) rolled a good new site back.
- `sb host` commands that need no project files work outside a Git checkout on a joined remote: `status` (alone or with `--name`), `plan --name`, `tailnet-name --server-held`, `destroy`, `stack down`, `stack sweep --owner NAME` and `stack reap`. They refused with `source_not_git_checkout`. Nothing is uploaded there, and they run at the same time.
- On a joined remote, a second `sb host` command from one checkout, while a job still uses the server's copy of it, says "Not submitted" with the id of that job. It reported `server_cli_acceptance_unknown` and "not safe to replay" although nothing had run.
- `sb host tailnet-name remove` keeps a DNS record that was there before the name was added. It deleted it.
- The first start of a Compose project has 15 minutes to download and build its images. It failed after 2 minutes. When the time runs out, the message says to run it again.
- A deployed Compose project downloads its images before it takes the port lock. Other projects on the server no longer wait for that download.
- The port check of `sb host apply` waits up to 45 seconds for one Docker command, 2 minutes in all, or 1 minute when it repeats the check just before the start. One slow `docker ps` of 15 seconds ended the apply.
- `sb host apply --generate` creates the missing generated secrets, also in a job on the server. The flag was ignored.
- `--generate` keeps a secret that another run created at the same moment. It could overwrite it.
- `sb test MODE --remote R --config-file F` starts the Compose instance with that file, so its `memoryMB` applies. The server used the default file.
- `sb host apply` says when it replaced the share gate and which share links stopped working: a warning on stderr and `share_links_dropped` in the result.
- `owner source destination is unsafe` names the folder and the `chmod` command that fixes it.
- `sb guide`, `sb run --help` and the docs say that files a run or job makes are not kept, and how to keep them.
- `sb e2e --remote` on a server without Node.js exits 1 with `playwright_node_missing` before it uploads anything. It printed a receipt and exited 0, and the job failed two seconds later. `--help` says that a remote run returns when its jobs are accepted.
- `sb host exec` hands `docker exec` the whole container ID, so a container that is named like another one's short ID can no longer receive the command. This part needs a migrated remote.
- `host_exec_stdin_timeout` says what to do: add `</dev/null` when the command needs no input.
- A refused re-apply of the same revision says why the running stack could not be checked. Only `--json` showed that before.
- `sb job-start --help` says that `--exact-project-dir` is for local jobs only, and the refusal says to leave it out.
- `sb remote provision` and `sb remote service migrate` watch the new service for five seconds before they report success, and `rollback` does too. A service that stopped right after its start counted as running, so the old version was never put back. The old version is watched the same way when it is put back; if it does not stay up, the backup is kept.
- A plain folder below your home directory is its own project. An empty `~/.git` or `~/.config/sandbox`, which other tools and Sandbox itself can leave there, made the whole home directory its project root.
- `sb job-matrix --spec-json` accepts an entry without `output_profile` and uses the project's default. It failed with "output profile is invalid".
- `panel_url` in `sb host stack list --json` was always null, because nothing could record the panel's address. `sb remote set-panel NAME URL` does that now.
- A container that a job starts with `docker run --label "sandbox.job.cleanup=$SANDBOX_DURABLE_JOB_ID"` is removed when the job ends, is cancelled or runs out of time. Without the label it keeps running, as before.
- `sb ci run` leaves no containers, networks or volumes behind when a job fails or runs out of time. Leftover service containers kept host ports busy, so the next run could not start.
- `sb hermes` reports a rejected SSH host key as `host_key_mismatch`, which is not retryable. It was a retryable `sandbox_home_unavailable` with a cut message.
- `sb ci run --remote` names the jobs the remote accepted when its answer was lost, instead of only reporting a transport error, and waits longer for the answer when it starts many cells.
- `sb plugin-check --archive` names the missing pin and where to set it, works on a server release that has no `.git`, and reports the phase and error behind a failed disposable run. `sb plugin-check` on an instance without the Plugin Check plugin prints the command that installs it.
- A remote Docker capacity check that gave no answer is reported as a check that failed and can be retried. It was reported as missing capacity that a retry could not fix. Sandbox now runs such a check once more itself before it refuses.
- `sb job-status --follow-children` judges a follow's apply job by its own outcome. It reported every such job as `child_lineage_invalid`, because a follow applies a commit it prepared itself.
- `delete_cmd` in `sb host stack list` includes `--owner` for the caller's own stacks, so the printed command works on a joined remote.
- `sb host stack down` works on a joined remote without `--owner`. The controller sends your git name, and refuses before it submits a job when the stack belongs to someone else. The server now compares the owner before the teardown; it used to skip that check for stacks in its own registry and refuse only afterwards.
- Stack cleanup keeps Docker's error text and tries a busy network five times. A network counts as removed only when Docker's network list no longer has it. `sb host stack down` shows that error when it refuses a stack in `reaping`.
- `sb host logs --apply-log` redacts secrets that older apply logs still hold, and shows at most 256 KiB.
- A queued job that failed to launch stores the cause in `result_json`, and `sb job-status --wait` prints it.
- `sb job-list` shows the same queue position as `sb job-status`. It showed the position from when the job was first queued.
- `sb job-reconcile` prints a typed refusal instead of a traceback.
- Plain `sb job-output` says when a page was cut and prints the command for the next one. It also says when text was removed from the page as a possible secret, because base64 there is damaged, and names the way to fetch the file whole.
- A slow or failed `ps` no longer fails a healthy job or stops a job's stop signal from being sent, and a running job's processes are listed about once a second instead of 20 times. A job left `cancelling` because its stop could not be proven no longer holds its slot, workspace lease and instance lock for good: reconciliation ends it as `interrupted` once its recorded processes are proven gone or the host has restarted. Jobs already stuck this way clear after the update.
- `sb host follow` no longer reports `target_lease_held` forever after an apply that withheld its rollback left its lease behind. A lease the next apply may take over, by the same proof, is not busy, unless that apply was stopped from outside (cancelled, at its deadline, or by a supervisor failure). A restarted host now also proves that the old holder ended. A nested apply that fails and leaves its own lease is recorded as `failed`, so the follow waits for a new commit or `run-now`.
- Scheduled cleanup no longer runs into its systemd limit while measuring disk use. Root measurements stop at their time limit, use only the time left and read `/var/lib/docker` once; the outcome and job retention are recorded first. The storage scan starts after the removals, or first when the previous run timed out. The storage panel names incomplete checks even when the folder scan finished.
- Job supervisors and detached container sweeps open the existing registry without a migration write. Retention finds old output before taking the writer lock. A supervisor that proves its WordPress exec child stopped can still remove that job's containers if a registry lock blocks the failure record.
- On macOS, deploy source checks use Git from the standard Homebrew directories ahead of Apple's Git. The probes still use a fixed environment.
- An unknown workspace name points to the on-disk checkout inventory on the same host. A job label still shows the checkouts its jobs used.
- WordPress sign-in from the panel and from `sb host login-url` on a joined server no longer breaks after a Sandbox update or a stack re-lay. It reads only the stack record, the `autologin` block of its rendered manifest and the running WordPress container, then refreshes the sign-in mu-plugin and registers a one-time token hash. WordPress code now runs as the docroot owner instead of container root, and the plugin write refuses symbolic links. The panel button still needs `share.agent_mint: true` in the stack's manifest (`sign_in_not_enabled` otherwise). Git and compose-file checks, the `sandbox-login` runtime version, share rows and leases, applied share state and the share window no longer take part, so `owner_share_upgrade_required`, `sign_in_upgrade_required` and `compose_file_uncommitted` cannot block it. Panel links last 120 seconds. A refusal shows its code on the panel (for example `sign_in_wordpress_not_running`) and in the audit row, and the panel journal holds the reason. `login-url --here` refusals use the same codes; `login_url_failed_after_install` and `autologin_not_declared` are gone. See docs/decisions/0011-simple-wordpress-sign-in.md.
- Panel sign-in and other server target checks work again for stacks with two or more compose files. They refused with `host_server_target_evidence_unavailable` (`compose_file_uncommitted`) because the redacting process runner stripped the NUL separators from the `git ls-tree -z` listing, so the entries ran together.
- Nested applies are admitted again on a host with a large job history. Admission and the job evidence readers copied the whole job registry into memory and refused once it passed 256 MiB, so every nested `host apply` on a busy server failed with `recovery_context_invalid`. They now read only the pages of the rows they need, whatever the registry's size. When admission still cannot read its own job's record before the deadline, it refuses with `recovery_job_evidence_unavailable` and no longer suggests preparing a new context. The fix runs on the host, so migrate remotes.
- `sb exec` and MCP `instance_exec` work on WordPress projects again (they refused with "project kind 'wordpress' does not support 'exec'"). The command runs as a `wordpress-exec` durable job in a one-off copy of the `wp` service, in its own Compose project `sandbox-exec-<job id>`; see README "WordPress projects using Docker". Public shapes: `sb exec --json` (local, attached) now has a top-level `ok` (the job succeeded with exit code 0, the same rule as remote exec and as the shell exit status) and `output.stdout`/`output.stderr` beside the combined page; the exec result can carry `stdout_truncated`, `stderr_truncated`, `output_incomplete` and `container_removed`; `sb job-reconcile` and MCP `job_reconcile` add `exec_containers_removed`, and `exec_sweep_failures` and `exec_sweep_error` when a sweep removed nothing or failed. No reconcile or cancel flag was added or removed, and the remote protocol shapes are unchanged. Containers left behind by a crash or a late create are removed by a label sweep once their job has ended. Remotes get this only after `sb remote service migrate`.
- On an nginx instance, a folder URL typed without its last slash keeps the port. `http://localhost:<port>/wp-admin` was answered with `Location: http://localhost/wp-admin/`, so the browser left the instance. nginx listens on 80 inside the container and built the redirect as a full address without the published port. `config/nginx-sandbox.conf` now sets `absolute_redirect off;`, so the redirect is `/wp-admin/` and the browser stays on the same host and port. Existing instances pick it up when their nginx container is next recreated or reloaded.
- `sb remote join` no longer stops at `joined_profile_unavailable` when the control service admits the caller but the server's tailnet SSH policy refuses Tailscale SSH. The registration is recorded with `ssh_access` denied (or `check_required` for Tailscale check mode). A requested `--front-door nginx` is kept as `front_door_requested` and recorded as `front_door` on the first lookup after SSH works and proves the same machine runs nginx; an observed Caddy is never pinned over it. The JSON result names the commands that need SSH and the exact `tailscale ssh USER@ADDRESS true` check. Until then `remote service status` exits 0 as `control_only` with that check; `job-status`, `job-start`, `job-output --remote`, `host stack` and `host apply` refuse with `tailnet_ssh_denied` (not retryable) and the check, `job-status` with exit 1. The refusal is concluded only when a bare `true` session is refused too, since exit 255 can come from the remote command. A server CLI request is reported `not_accepted` only for a request id generated by that call; a reused id stays `unknown`, and check mode is `tailnet_ssh_check_required` with acceptance `unknown`.
- Clean URLs work on Linux again. The installed proxy helper checked its own owner with a macOS-only `stat` form, so on Linux every privileged action refused with `installed helper must be owned by root` and `sb ensure` fell back to `http://localhost:<port>`. **Linux machines that already set up clean URLs must run `sudo tools/proxy-helper.sh install` once** to replace the installed copy; `sudo -n /usr/local/libexec/sandbox-proxy-helper installed-status` then prints `ready`. macOS is not affected.
- `sb host stack down` and `sb host destroy --confirm` no longer sit silent to the job deadline while other applies hold the host's locks (feedback 66252fd8). The waits for the target lock and the host state lock before the teardown now share one `--lock-wait` budget (default 600 s), a busy lock is named on stderr while destroy waits (also for the state lock after the teardown), and running out fails `host_lock_busy` with nothing removed. Before, each lock got the full wait in turn, so a down queued behind another stack's long apply outlived its 900 s job.
- The `sandbox-login` gate's health check probes every 2 s while it starts (`start_period: 120s`) and then once a minute with 3 retries, like the setup templates, instead of every 10 s in every stack. Stacks pick it up when they are next applied. `start_interval` needs Docker Compose 2.20.2 and Engine 25: on an older host a gated apply now refuses `login_service_docker_too_old` before any effect, naming both versions.
- A hosted apply no longer fails `secret_file_epoch_mismatch` after a healthy start because another stack's `stack up` wrote the shared secrets file meanwhile (feedback bca4e8ac). When the file changed, the apply re-derives its own bound values' HMAC identities from it and passes only if every one still matches; a change to its own values still refuses. Recovery is unchanged and still reads no secret source.
- The follow timer kept running the release that added the follow after `sb remote service migrate`, so its polls, attempts and applies stayed on old code. The timer now runs `$SANDBOX_HOME/sb-src/sb`, and `sb host follow run-now` rewrites a timer an older release wrote before it starts the poll.
- `sb host share create|list|revoke --name|--target` works for stacks a joined server records, including stacks its own `host follow` applied (feedback f0176eae). They ran only against the controller's registry and refused `host_target_unknown`. The controller now calls `sb host share ... --here` on the installed owner, which resolves its own stack and changes the gate there; for `create` only the token's SHA-256 crosses the channel. Control protocol 28: migrate remotes to use it.
- A blue-green apply no longer fails `compose_recreate` with a bare `exit=9` when a shared service restarts right after the base recreate (a setup container under `restart: unless-stopped`, seen on pr-hub-642). Rejoining the side network retries a restarting container for about 30 seconds and reads membership from the container itself; a container that still cannot join names the service, container, network and Docker's error.
- A follow whose own earlier attempt was interrupted mid-apply no longer fails `required_evidence_missing` on every later poll (feedback 4c09145b). The attempt retires that delivery itself when the follow's audit proves it submitted it, then applies. A delivery the follow did not start is left alone, and `follow status` names the exact `sb host retire-delivery` command in `last_check.reason` and `last_check.next_command`.
- `sb notes sync` no longer duplicates notes that already exist when `.notes.json` is missing or has no entry for a file. It looks the file up among your tailnet markdown notes by stored filename (the service's slugify of the file name), then by title. It adopts a match only when its content already equals the file, and otherwise fails the file with `notes_adopt_differs` (`--adopt` overwrites, `--create-duplicates` publishes anew) or `notes_adopt_ambiguous`. Public and HTML notes are never adopted. Notes that sync or `sb notes create --file` publish store the source file name as their download filename. A bare `sb notes login` with no selected service prints the full command to run.
- `sb host stack up` and `down` no longer refuse a slug for good after one refused apply submission. A refused `job-start` records as failed. A record left unsettled (including `submission_failed` records from older versions) is settled by the request id the job was admitted under: with no admission row and no job running from the stack's worktree, the slug is free; a recorded row is judged by its job; an unreadable job registry says to retry. A `submitting` record stays fenced for 300 s after it was written.
- `sb preview destroy` can be rerun after a delete step that ran and failed (a remote exit 1-123, or a Cloudflare 4xx or rejection). A timed-out or lost step stays unknown. `sb preview cleanup` skips a preview it cannot remove, removes the others and exits 1 naming the skipped ids. Previews created before custody fields existed are still never destroyed.
- `sb host exec` on a joined remote keeps polling after a failed observation of a running job (backing off to 5 s) and reports observation unavailable only once the original deadline passes.
- Host-local image provisioning, the image staging ledger, CI workspace cleanup metadata and the tailnet-name remote program no longer refuse a path below a traverse-only ancestor (such as `/home` at 0711, as on xCloud-style hosts): their descriptor walks open such a directory `O_PATH` instead of `O_RDONLY`.
- Lost-launch recovery no longer fails a `sb host exec` with stdin that is waiting more than 120 s for a job slot; such a job is left alone until its own deadline.
- A remote provisioned before the acceptance-receipt contract (its recorded capabilities predate it) no longer refuses every job after `sb remote service migrate`: when the recorded list lacks a required contract, Sandbox reads the installed runtime's `job-capabilities`, bound to the recorded marker and revision, and accepts on that.
- A job supervisor waits up to 60 s on a busy job registry instead of failing its job with `database is locked`.
- `sb host ...` commands sent to a joined server (`stack list`, `status`, `retire-delivery --name`, and others) report a failure that happened before submission as `acceptance: not_accepted`, with the refusal's own code, when Sandbox generated the request id. Examples are a working directory that is not a git checkout and a Docker network capacity refusal. Before, every such failure read `server_cli_acceptance_unknown` although nothing reached the server.
- `job-start`, `job-list` and the other remote job commands print a JSON error instead of a Python traceback when remote home resolution times out (`remote_home_resolution_timeout`), job capability discovery fails (`remote_execution_capability_unavailable`), a source lock is held (`remote_materialization_busy`) or a read-only job command times out (`remote_control_timeout`). `retryable` is true only where a retry can clear it.
- A stack apply's port probe checks only the applied target's own ports, and `sb delivery inspect` has a 60 s budget.
- A follow attempt runs in its own scope with umask 0022, so the oneshot tick no longer kills it and files it writes are readable.
- `sb server config` reading a fragment file on Linux: a file that could not be opened (a final symlink, a directory, a missing file) raised `AttributeError` on `errno.EFTYPE`, which exists only on BSD/macOS, instead of refusing with `fragment_source_unsafe`.
- `sb secrets ownership classify --check-destination` no longer times out on large profiles. It used the destination's per-request `timeoutSeconds` (30 s) as the deadline for the whole check, which sends one GET per mapped name, so a 146-name profile always failed with `operation_timeout`. The check now has its own `--timeout-seconds` (default 300, 1..3600, like `migrate`). The destination and its authority are unchanged, so no credentials need re-placing.
- `sb ci run` now finds a secret named inside a compound expression, such as `${{ secrets.FREE_REPO_TOKEN || github.token }}` or `secrets['X']`. Before, only a bare `${{ secrets.X }}` counted, so a workflow whose only secret had a fallback ran with neither and failed in its step instead of being refused before anything started.
- `sb ci run` no longer asks for the secrets of a step whose condition is exactly `${{ !env.ACT }}` (or `!env.ACT`). act sets `ACT`, so the step never runs there, and its secret blocked a run that does not need it.
- PostgreSQL recovery accepts schemas with more than 10,000 columns or constraints, such as the `infisical` profile's partitioned audit log. Observe and capture of that profile used to stop with `acceptance_unknown`. The 8 MiB schema size bound is unchanged.
- A failed `sb recovery postgres` helper run now says where it stopped: the error message and `error.detail` name the step, a fixed reason, the schema check or the failing command and its exit code. No rows, SQL errors or other output are reported. Other recovery messages stay fixed.
- `sb host login-url --remote R --name <stack> --confirm` (or `--target <project>/<environment>`) now works for a stack on a joined Tailnet remote. Before, it looked for the stack in the controller's own records, which the server keeps, and refused with `host_target_unknown`, or failed when a separate SSH session to resolve the remote's home timed out. The controller now makes the token and sends only its hash; the server resolves the recorded stack, installs the hash and records the issue, and the controller prints the link on its own terminal. The token never crosses the SSH channel, the link is never in argv, job output, a log or a state file, and both sides refuse inside a durable job. A runtime without the new contract is refused with a migrate hint before anything is issued. A connection that never opened, or a timeout, is retried up to three times with the same hash, so a retry cannot issue a second link. `host stack up` now reports the site URL and, for a WordPress autologin template, the `sb host login-url` command that prints the link once its apply succeeds. Control protocol 26: migrate remotes to use the new path.
- SSH sessions that do not share a connection, which includes every command over Tailscale, now send a keepalive every 10 s and end after 30 s without an answer. Before, ssh waited on a connection that died while the Mac slept or the network changed until the caller's own timeout ran out, which took 37 minutes once because that timeout does not count sleep. A remote command may still print nothing for as long as it runs. A Tailscale SSH check-mode browser login that stalls inside an existing session now ends about 30 s after its URL appears; Sandbox already treats check mode as denied.
- Joined `host exec` that loses its submission receipt, for example because the Mac slept during the submit, now looks up its own request ID in the server's job ledger once, within a 15 s budget checked between its two reads (a sleep during one read can stretch it, and a late reply is discarded), before reporting. If exactly one local server-cli job has that request ID and the same provenance and source the client sent, the job's result is read as usual; if that read fails, the client reports `acceptance: accepted` with the `job_id`. No match, more than one match, a different request or a failed lookup still reports `server_cli_exec_acceptance_unknown`. Nothing is submitted again. A job whose result cannot be read now hints at `sb job-status`.
- Joined `host exec` no longer spends about 80 s re-hashing the installed Sandbox source before running a command, so a `--timeout` under about 100 s no longer always times out. The server takes the target's lease only when the command, its kill grace and the lease release fit the deadline, clamping the command's timeout to fit or refusing with `host_exec_timeout` before taking the lease. The client adds those 25 s to its deadline, so the command gets the requested timeout less only the time before acceptance, and a job is no longer killed at its deadline between taking the lease and releasing it. A command that runs into its own `--timeout` still keeps the target's lease until the next exec takes it over (below). Update controllers together with the server: an older controller against this server refuses a `--timeout` of about 25 s or less. A lease held by another job is `host_target_busy` (exit 1) and a deadline that passes inside the job is `host_exec_timeout` (exit 124), instead of `host_exec_transport_failed` (exit 255). With `--name`, a missing-evidence refusal now hints at `sb host stack up` instead of `sb host classify`.
- Joined `host exec` takes over a target lease left by an earlier exec job, so a command that reached its own `--timeout` or was killed no longer leaves every later exec `host_target_busy` until the lease is removed by hand. The takeover happens only under the lease's own lock, only when the holder is the exec lease of a top-level server-cli job in the server's registry that is terminal, recorded its owned work stopped, ran against the same target and has no recorded process still running, and it is written to the host-exec audit with both job ids (a failed audit write prints a warning and does not stop the exec). It proves the job's own processes stopped, not a command Docker left running inside the container. Leases of applies, destroys and other controllers are never taken over, and an `interrupted` job is never taken over. The `host_target_busy` message now says which leases need removal by hand.
- A durable job that ends by itself (`succeeded` or `failed`) now records `owned_work_stopped: true` in its `result_json`, as a deadline, stall or cancel stop already did. Before, only the supervisor's own stops recorded it, so the exec lease takeover above and `job-reconcile` refused an exec whose command reached its own `--timeout` (it exits 255 and ends `failed`). The supervisor records it only after checking, before it reaps the command, that nothing in the command's process group or session still runs, that no descendant it saw is still running, that nothing still holds the job's output pipes and, on Linux, that no same-user process still carries the job's `SANDBOX_DURABLE_JOB_ID`. A same-user process whose environment cannot be read, such as an SSH server's per-connection process, is skipped when it started before the command. Otherwise its parent chain decides: a parent outside the processes that can adopt an orphaned job process (the supervisor's ancestors, the supervisor, the command and init) that started before the command proves it is not the job's, so a Tailscale SSH session that the exec client opens while the command runs to poll its status no longer denies the proof; reaching one of those adopters, a parent carrying the job's ID, a parent that cannot be read or a chain deeper than 64 still denies it, and the takeover then refuses as before. The environment scan stops after 2 s and then records the proof as missing, so a process stuck in the kernel cannot keep a job from ending. If any of these fails, it records `owned_work_stopped: false` with the reason in `unproven`, and the job's lifecycle and exit code are unchanged. A process that left both the group and the session and also cleared its environment or changed user is not detected, the same as on the stop paths. Stack source repair also accepts a job that ended by itself as a stopped source consumer; it still scans for live processes itself.
- Joined `host exec` now reports the server's own refusal of a target (`host_server_target_evidence_unavailable`, `host_target_busy` or `host_target_invalid`) with a hint, instead of the generic `server_cli_exec_unavailable`. Nothing is accepted and there is still no controller fallback.
- `host exec --target PROJECT/ENVIRONMENT` on a joined remote keeps working after a reapply. A succeeded apply moves an existing classified target's lifetime commit to the applied commit, without changing its lifetime or TTL, and `host classify` takes the commit, and the route hostnames when the summary lists any, from the server's summary of a succeeded apply instead of the controller's older history, which could record renamed hostnames and miss the primary one. Apply still creates no lifetime record: run `sb host classify` once for a non-stack target before exec.
- A refused autologin sign-in answers 403 instead of 500. A sign-in posted without the site's own origin now says "This sign-in must be opened in a browser from the stack page." so it can be told apart from a malformed or spent link.
- A hosted target with the managed `sandbox-login` gate (`share:` or `autologin.login_service`) and a `pushed_commit_sha` revision key now reaches ready. The gate receives each declared key from the apply's environment file, so its revision is proved like the application's services; an application service without the key still keeps the target out of ready. On a target with the gate, a revision key starting `SANDBOX_LOGIN_` (in any case) is refused. As before, every apply of a new commit recreates the background services, the gate included, so its share links and sessions reset.
- `sb wp` keeps piped stdin for the WP-CLI command instead of losing it to an internal probe. On a remote, with `--async` and under managed-native, commands that need stdin are refused up front, so `option update KEY` no longer risks writing an empty value.
- `sb apply` and `sb ensure` refuse a change to a server the project declares with `apply_server_change_refused`, and no longer revert a prior `sb server` when the config declares none. Use `sb server`, which does not yet verify or roll back.
- `sb snapshot list` refuses instead of saving a snapshot named `list`, and points to `sb snapshots`.
- `sb wp plugin install`, `theme install` and `media import` keep a local file's extension when staging it for the container, so WP-CLI recognises a local `.zip` or image.
- WordPress bootstrap readiness accepts the older `wp-includes/class-requests.php` layout on cores below 6.2, so a PHP 7.4 image no longer times out at 30 seconds on a site that is ready.
- `sb preview list` no longer prints the saved login URL, which can hold an autologin token, and honours `--remote`.
- The V2 reservation recovery snippet in `docs/remote-hosting.md` no longer fails on a host whose `python3` is older than 3.10.
- The dashboard and wp-admin refuse a second action on a busy instance with `instance_busy` instead of
  queueing it silently, except read actions and creating an instance. wp-admin can no longer delete a
  snapshot while a restore is reading it, which used to restore the database and silently skip uploads.
  Refusals are per `sb web` process. A sweep whose configuration cannot load now ends as failed instead of
  running forever.
- `host destroy` re-reads local state and makes its Cloudflare calls and state removal under the state lock, after the remote teardown. On one controller, a target that applies onto a record during teardown keeps it, reported as `kept_shared`.
- Recording a storage authority revocation refuses a row that names no remote, or neither a promotion nor a binding. Reading one that already exists still blocks authority.
- Dashboard and wp-admin snapshot jobs no longer mix output when one starts while another runs, and no longer leave the process's stdout pointing at a finished job. Bridge jobs now wait their turn like every other dashboard action, and a waiting job's console says so.
- `host destroy` reads `nothing to remove` once only images it does not own are left. The probe now counts the same `<compose-name>-*` tags teardown removes, and other labelled images are listed as kept, never removed.
- `sb ensure --remote` reports SSH failures as `remote_authentication_failed`,
  `remote_unreachable` or `remote_connection_lost` instead of
  `remote_empty_output`, naming the likely cause. Completion stays unknown: inspect before retrying.
- `host destroy` reads a DNS record saved with a complete snapshot before acting, and only touches it if its name,
  type, content, proxied status, TTL and comment still match what Sandbox last wrote and no other hosted target
  holds it. A record with an incomplete snapshot is left in place. Records saved earlier have no snapshot and are still acted on unread; the dry run lists every DNS
  action and marks those. `host apply` keeps first-adoption provenance across re-applies, so a record Sandbox
  created is deleted rather than restored, and a reused nginx Origin CA certificate keeps its ID.
- `job-*` control commands with `--remote` no longer write local Compose files first, so they run on a full
  local disk; `job-artifact-get --output-file` still needs local space for its file. Remote SSH commands no
  longer read the caller's stdin, so a `while read` loop around them processes every line.
- The `sb web` dashboard polls each job with one request in flight, so a slow response no longer
  duplicates output. A failed or stalled poll now ends and frees the dashboard instead of freezing
  refreshes until reload. Closing the drawer or starting another job no longer stops a job from
  reporting its end, and polling never resubmits a job.
- Storage authority capability evaluation never reports `proven` or adoptable until a protected
  writer provides a verified human review. A complete chain, one whose promotion names the requested
  remote, the same binding and both observed revisions and is unexpired and unrevoked, reads
  `implemented_unproven` with `acceptance_state: complete`. On a supported platform every named check
  reads `unknown`, except parity `fail` on drift, and the unobserved identity digests are null. Malformed values and unreadable revocations
  never count as a chain. Evaluation no longer writes lifecycle state, and unreadable state is refused and left
  in place instead of being reset, which used to erase recorded revocations; the capability check then
  fails with `authority_unavailable`.
- `sb visit` repairs a missing headless Chromium instead of failing before navigation
  when the browser cache was cleared, and install progress no longer reaches stdout.
- Repository guidance no longer contradicts itself: `CLAUDE.md` matches the read-only
  `main` rule, `specs/README.md` indexes specs 066-069, and release guidance no longer
  requires the `app.py` helper namespace.
- `sb secrets ownership` and scoped runs report an invalid local configuration as
  `input_invalid` (exit 2) instead of `provider_failed` (exit 4).
- `sb visit` reports the final document's status after redirects, so a redirect to a
  404 fails the visit, and a navigation during the login step no longer decides the
  result.
- `sb wp` stages host files for `plugin install`, `theme install`, `media import`
  and `eval-file` when WP-CLI global options precede the command, and the remote
  host-file refusal recognises the same forms. `eval-file` no longer rewrites
  arguments passed to the script.
- Explicit non-empty `SANDBOX_HOME` runs skip writing the legacy checkout-root
  `.env` compatibility file, preventing isolated state runs from rewriting shared
  checkout state while preserving existing output when `SANDBOX_HOME` is unset
  or empty.
- `sb secrets run` ordinary child timeouts now exit with status 124 after
  printing the bounded result instead of returning 0. Operator session lifetime
  expiry retains its separate contract.
- Retention sweep no longer counts no-op candidates as cleaned jobs. Those rows
  still consume the bounded scan budget; when `truncated` is true, callers must
  pass the returned `cursor` via `--cursor` to continue across processes. The
  envelope includes `cursor`, `limit`, and `truncated` fields (control protocol
  21). Retention safely handles malformed timestamps without
  crashing, reaches noncompleted terminal candidates with present `finished_at`
  timestamps so unindexed physical output is reclaimed under age and pressure
  sweeps, distinguishes completed cleanup from legitimate policy retention
  (which remains `ok: true`), handles per-row retirement and cleanup failures
  within sweeps while preserving fail-closed direct cleanup exceptions, and
  truthfully reports failed workspace releases and candidate errors with
  `ok: false` in both individual cleanup outcomes and the sweep result envelope.
  A CI archive removed before its retirement could be recorded no longer leaves
  the job failing every later sweep: retirement records its attempt first, and a
  later cleanup records the removal once the registry accepts the write. An archive
  missing with no recorded attempt still refuses.
- Remote diagnostics use stderr only, bound complete-line tails before decoding,
  and redact bare OpenSSH hosts/ports, usernames and remote paths before display
  truncation. No extra remote lookup or protocol change is introduced.
- Local-image remote-command failures preserve the exit status and bounded,
  redacted diagnostics instead of discarding the reconciliation error. Document
  the permission-only repair for legacy 0664 reservation ledgers; strict ledger
  validation and protocol 17 are unchanged.
- V2 readiness reads stdout only; SSH stderr warnings are captured separately
  in bounded diagnostics and cannot block a valid worker acknowledgement.
  Garbage on stdout still refuses before upload. Protocol 17 is unchanged.
- Local-image receipt publication strictly parses publisher acknowledgements
  with exact integer schema checking, duplicate key refusal, and bounded UTF-8
  frames; transport loss, subprocess timeouts, and malformed frames fail closed
  as typed publication-unknown without exposing diagnostic details.
- Shared-bundle reservations now start under the engine lease after proven
  orphans for that target are reconciled. A reservation-verified worker readiness
  acknowledgement precedes upload; early failures release their reservation.
  Persistent reservations remain for live workers and quarantined imports.
- Release accepts same-owner non-writable 0644 ledgers from older clients,
  tightens them to 0600, and waits boundedly for the ledger lock. Cleanup failures
  preserve the original error or successful publication and report pending cleanup.
- V2 builders require Docker >=25 and containerd. V1 archive cleanup is restored;
  ordinary reservation expiry is unchanged. V2 reserves at least 3x the full bundle
  with a default 1 GiB floor, scales load timeout, and fences uncertain imports.
- Control protocol 22 (current: 27, oldest served 1, `sandbox/remote_runtime/protocol.py`). Migrate runtimes from the upgraded checkout
  before bumping client pins: review `sb remote service migrate NAME --plan --json`,
  authorize `sb remote service migrate NAME --confirm --json`, and verify with
  `sb remote service status NAME --json`. Older runtimes cannot serve this client,
  including v1-only verdict-gated commands. No remote migration is performed here.
- Protocol history: 14 introduced v2 and recorded existing `cmd_retention` drift
  (`commands`, `remedy`, `skipped`); 15 added quarantine and 16 added persistent
  operation reservations. Their lifecycle corrections ship under 17; 18 added retention sweep cursor continuation envelope fields; 20 adds read keys for cleanup state kind and the structured per-candidate outcomes of retention sweeps (19 was never released); 21 adds the recorded CI archive retirement attempt. 22 records the read-only storage inspection payload.

### Security
- The remote control service checks `Host`, `Origin` and, for a POST, the `application/json` media type on every route, not only `/mcp`, and refuses a repeated `Host`, `Origin` or `Content-Type` header or an empty `Origin`. A web page opened on a tailnet machine could otherwise post to `/resources` with no token (tailnet members need none) and delete files, or read `/diagnostics` and `/inventory` through DNS rebinding. The CLI and MCP clients are unaffected. The check runs on the remote: upgrading only the controller protects nothing, so run `sb remote service migrate`.
- A remote resource `remove` request deletes only the download cache (`runtime/dl-cache`), by descriptor and without following a link or entering a mount. It used to delete any path under `runtime/` or `deploy-src/`, such as the job registry or a hosted site's source. `sb resources cleanup --scope stale` now removes a stale workspace checkout through the guarded reclaim executor's own `reclaim_checkout` action: under the host reclaim guard that checkout publication and job admission take, it checks that the checkout is still the device and inode the cleanup revalidated and has no new lease, rechecks jobs, reservations, mounts and every Compose project of the workspace, and removes only that checkout. It never stops or removes a container, volume or network: a checkout whose stack still has any, or whose container evidence cannot be read, is kept. The stale plan also leaves out a checkout with an unexpired workspace lease or a running `sandbox-<workspace>-<label>` instance. An older controller asking an upgraded remote to `remove` a checkout gets `worktree_requires_reclaim`. The reclaim executor itself now accepts only what reclaim plans hold (a checkout directly under `deploy-src`, a `.drive-volume-fallbacks-*` directory directly under `runtime`, a workspace volume) and refuses every other path as `path_escape`, so the job registry, job folders, hosting state, leases, recovery data, releases and receipts cannot be targeted through `reclaim` either. It also refuses a scratch directory that names containers, keeps a base checkout that a container binds (also through a parent directory), finds a Compose project that only a network is left of, and drops a workspace record only when that record's own checkout is the removed path, checked under the workspace lock. An older remote reports no checkout identity, so stale cleanup never asks it, reports `checkout_reclaim_unsupported` and keeps the checkout until the remote is migrated. The checks run on the remote: upgrading only the controller protects nothing, so run `sb remote service migrate`.
- WordPress instance ports are published on `127.0.0.1` instead of every network interface: the web server, MariaDB, the Mailpit inbox and its SMTP port, and the OpenLiteSpeed console. On Linux the web server port is also published on Docker's `docker0` gateway when the host owns it (the database, Mailpit and the console stay on loopback), so `host.docker.internal` from the clean-URL proxy, `sb ci` jobs and the loopback mu-plugin keeps working; when it cannot be (another bridge, rootless or VM engines, engine down) one `note:` line says so. Containers still reach each other by service name. Existing instances move to the new binding when their containers are recreated (`sb up --instance NAME`); volumes are kept. Remote hosts get it after `sb remote service migrate`. The checked-in `docker-compose.yml` binds loopback too.
- `exposeToNetwork: true` in a project's own config (best in `sandbox.config.override.json`) publishes that instance's ports on every interface as before, for testing from another device. The machine-wide config cannot set it, a copy deployed under `$SANDBOX_HOME/deploy-src/` never exposes, and a non-boolean value is refused when the config is read, before anything is written (`sb ensure --json` reports `expose_to_network_invalid`). `sb up` and `sb apply` print a line for an exposed instance.
- `sb status` (text and `--json` `port_exposure`) compares the configured binding with what the running containers publish, says "not known" when they cannot be read, and names `./sb up --instance NAME` when they differ.

### Added
- Opt-in local-image v2 receipts (`--receipt-version v2`) bind one shared raw
  save bundle, with closed image membership and version-aware apply readers.
  V1 remains the default and rollback format. The receipt contract introduced
  protocol 14; the current fixes above require 17. No installed runtime or
  deployment is changed by this source work.
- Hosted local images (spec 068). `sb host image build-local` builds an exact
  clean revision for `linux/amd64` with hosted Compose inputs and writes a
  bounded non-secret receipt; `host image push-local` confirmation-gates a
  registered-transport upload, skips exact remote images and publishes an
  immutable remote receipt. `host apply --local-images DIGEST` revalidates the
  source, target, Docker daemon and exact config/platform/layer identities
  before the existing hard no-build/no-pull lifecycle. A dedicated SSH-held
  remote-engine lock serializes load, verification and receipt-bound apply
  before delivery admission. Receipts retain a builder store ID separately from
  the portable archive configuration ID required on the destination, supporting
  Docker 29 containerd-store builders without digest aliases. The initial control
  contract used protocol 13. Apply also verifies the actual remote Compose render;
  local rendering refuses Docker-client-dependent image interpolation. Transfer
  pins registration, gates readiness before writes, validates target path slugs,
  caps every step with the aggregate timeout, and fences surviving load workers
  from subsequent transfer/apply owners.
- Secret-manager hardening binds each controller credential to the canonical
  project root and Infisical endpoint, exact selector, MCP grants and fixed consuming profiles;
  authority changes require explicit credential placement with no legacy-item
  migration. Provider OS-store reads/status, DNS and HTTPS work now shares one killable helper
  deadline, unsafe provider control characters fail closed, and brokered child
  groups are ended on every exit with wrapper/symlink/set-id escalation refused;
  supervised-session group cleanup is bounded below four seconds.
- Remote storage floor (spec 066). `sb remote set-storage-floor R --gb N` records free
  space that remote test/job work must leave for hosted sites; every remote deploy
  then refuses before any upload with `remote_storage_floor` (free, reserved,
  estimate and floor in the message) when it would cross it, or when free space
  cannot be measured. Concurrent submissions reserve their estimate for 45 minutes.
- `sb host heal --remote R [--target P/E] [--confirm]` lists hosted containers that
  exited after exhausting their on-failure restarts and starts exactly those, only
  while free space is strictly above the floor.
- Workspace reclaim removes the workspace's whole Compose project (containers,
  unshared volumes, networks) before its checkout, and treats a workspace whose
  retained jobs all finished more than 6 hours ago as a safe-tier
  `finished_job_idle` candidate (needs `sb remote service migrate`). CI job-cleanup
  uses the same stack teardown behind its identity checks and retains source and
  cleanup state if teardown fails.
- `sb host destroy --remote R --target PROJECT/ENV [--confirm]` removes one hosted
  target on the nginx front door: Compose containers, volumes, networks and its own
  image tags, edge route and certificates, remote
  runtime directory and generated secrets, the Cloudflare DNS records Sandbox
  created, the Origin CA certificate, and the local state entry; the deploy source, shared by the
  project's environments, is kept. It works from recorded state alone, dry-runs without
  `--confirm`, keeps state when any step fails, and refuses a Compose name shared
  with another recorded target. New target mutation capability `destroy`.
- Per-target hosting foundations (spec 060 Phase 1-2). A remote coordination
  program under `<remote SANDBOX_HOME>/runtime/hosting-leases` (one flock,
  owner-only files) keeps per-target leases with fencing tokens, a FIFO wait
  queue, holds of at most 4 h, build slots under a per-remote cap (default 2)
  and a 60 s remote-wide lease. The store lock wait is bounded at 10 s (a
  busy store refuses `lease_authority_unavailable`, reason `store_busy`), and
  a build slot lives as long as its renewed target lease (an unreadable or
  malformed target falls back to the slot's cached expiry). Coordination is not
  enabled by `sb remote service migrate`; enabling ships with the state
  conversion (T028). Until a remote is enabled, a coordination call refuses
  `lease_authority_unavailable`. Controller state for
  a remote converted to per-target files lives in
  `runtime/host-targets/<sha16>.json`; only changed targets are written, and
  a corrupt file affects only its own target, and the coordination listing
  reports a malformed or foreign record as unreadable. A malformed build slot
  still follows a live matching target lease, otherwise lives until its cached
  expiry (or is dropped without one); an unexpired malformed shared lease
  refuses `remote_record_unreadable`, and a recorded pid too large
  to probe keeps its fence. Remotes that are not converted keep using
  `hosts.json` unchanged. The control protocol is now 8.
- Docker-pool plan digest (spec 063 US4). `sb remote docker-pool` plans list
  the remote's hosted targets, the other running containers a daemon restart
  would also restart, a 16-hex `plan_digest` and the no-restart range
  alternative. `--confirm` now requires `--plan-digest D`
  (`docker_pool_plan_digest_required` otherwise), and an apply whose targets
  or container count changed since the plan is refused
  `docker_pool_plan_changed` with zero restarts. `--recover-interrupted` is
  unchanged and digest-free.
- Remote readiness (spec 063 US2). `sb remote readiness [NAME]` and the MCP
  tool `remote_readiness` report six rows (registration, reachability,
  runtime compatibility, capacity, ownership repair, handoff) under a 60 s
  deadline, each with a CLI remedy. Every remote submission, including
  `ensure --remote`, runs the check first and refuses on a `not_ready` row
  with `remote_not_ready_<aspect>` before any source byte is transferred; a
  passing proof is reused for 300 s at the same recorded runtime revision
  and generation (a migrate, provision, `up` or range assign rotates it before changing
  the remote, and refuses if it cannot).
  The refusal is an admission refusal: CLI `--json`, MCP tools and detached
  resource jobs return the `blocked` envelope with its `remedy`, and human
  output prints the remedy; this includes `ensure --remote` and the async
  MCP `run_e2e`/`ci_run` launches, and an unknown or unprovisioned remote
  (`remote_not_ready_registration`), also when MCP `run_tests` selects the
  project's remote automatically. `sb doctor` covers the project's declared remote, registered or not.
- Remote selection refusals (spec 063 US3). `unknown_remote` names the
  refused remote, whether the caller or `runtime.remote` chose it, and the
  registered remotes; `ambiguous_remote` (now a `remote_not_ready_registration`
  refusal) lists the candidates; refusals, readiness results and MCP
  submission results report `remote_selection`. MCP `run_tests` no longer falls back to a local run on an
  ambiguous remote or a remote without `job.exec`; pass `local=True`. An
  explicit local run while the declared remote is not ready states the remote,
  the failing row and its reason (CLI stderr, MCP `run_tests`/`job_start`
  result), and MCP `run_tests(local=True)` now passes `--local` to `sb test`.
  A local `sb e2e --async` or `sb ci run --async` coordinator is now launched
  with `--local`; before, it could select the project's declared remote.
- Development ranges on a remote (spec 063, first slice). `sb remote
  network-range propose|assign|list` proposes, plans or (with `--confirm`)
  records an operator range checked against Docker networks, host routes,
  Docker's default pools and CGNAT; `remote provision` reports a proposal and
  never assigns. Capacity admission now words a remote without daemon pools as
  `missing_pool_evidence` naming the range remedy, and its evaluator can count
  unallocated range capacity and refuse range exhaustion with a bounded
  allocation table and release commands. Control protocol 2 (range store) and
  3 (range fields in the admission refusal) wire them in:
  admission counts range capacity read-only, the runtime allocates one
  subnet per created network before a stack's first `up` (built-in and
  generic Compose including ownership repair, detached jobs, introspect,
  the MCP wp-cli fallback) and passes a subnet override, and instance teardown, `workspace reap` and
  retention expiry free the allocations (every reap sweeps unregistered
  instances, removing their networks first and retrying any still in use).
  Prepare, Compose and release are serialized per instance (a detached job's
  launcher inherits the lock until its Compose run exits); an allocation
  refusal during `apply` rolls back; exhaustion and collisions surface as
  typed codes, and the public admission refusal carries the allocation table
  and release-then-reap commands.
- Remote runtime coexistence (spec 061). Each runtime declares a control
  protocol range; `remote service status` reports `control_protocol` and a
  `compatibility` verdict, and remote consumers (workspace preflight, hosted
  apply eligibility, recovery, server capture, Postgres recovery, host memory)
  accept a different revision that serves this controller's protocol.
  `--strict-runtime` / `SANDBOX_STRICT_RUNTIME=1` keeps exact matching and
  holds an expiring pin on the remote; `sb remote pin list|release` manages
  pins, and a confirmed `remote service migrate` refuses over unexpired pins
  unless each is acknowledged with `--break-pin HOLDER`. A shape guard fails
  the test suite when transport payload keys change without a protocol bump
  (`python -m sandbox.remote_runtime.shapes --write` records them after one).
  Pin protection holds across the install itself: every install path runs its
  remote install under the pin flock, held until the install process exits
  (so installs never overlap, older controllers' registrations wait, and a
  dropped connection releases nothing); strict calls re-check the installed
  revision after registering; pins are capped at 64 per remote; and the shape
  guard fingerprints embedded remote programs and counted per-payload
  signatures named by function, binding site and nested key path, plus
  per-payload subscript writes and read key paths, on both the controller
  transports and the runtime's `sb workspace` / `sb job-*` / checkout
  response producers, plus key paths of real runtime receipts (jobs,
  artifacts, workspace status, checkout) sampled from those producers (manifest format 10). Strict refusals are honored by recovery, server capture and
  Postgres recovery even when the revisions match.
- `sb ensure`, `sb apply`, and `sb test`, plus their MCP counterparts, accept
  an explicit project-local `--config-file` selector when paired with
  `--project-dir`. Selection is fail-closed, owns one sibling descriptor
  family, preserves project-root-relative paths, and forwards remotely only as
  a validated project-relative path.

### Changed
- Remote control requests survive a control host that stops resolving: they connect
  to the recorded `origin_ipv4` with TLS still verified for the control hostname and
  warn, and without an origin the error names the unresolvable host (2026-10-12: the
  `.bd` registry dropped the `asb.bd` delegation and `sb-xcloud-london.asb.bd` went
  NXDOMAIN, failing lenzora deploy preflight with `recovery_target_identity_unavailable`).
- The local remote-registration lock is per remote: work holding one remote no
  longer blocks registration changes or listing of another, and a busy lock
  reports its holder (pid, command, start time). Mismatch refusals name the
  real remote in runnable remedies instead of `<name>`, `--remote NAME` or
  "sync the remote runtime revision".
- `sb` resolves its repo-local `.cli-venv` interpreter against the script's own
  directory instead of the caller's working directory, and also tries
  `python3.14`. Running `/path/to/sb` from another directory, including as a
  `job-start --local` command, no longer fails with "sandbox needs Python >=
  3.12" when only an old system `python3` is on PATH.
- `sb secrets run` text output labels the selected keys as `  keys=A,B`
  instead of printing each bare key name on its own line, so a key name can
  no longer be read as the first line of the child's output. A non-zero child
  exit now reports `child_failed: the command exited with status N; secret
  delivery succeeded` after the child's output, not before it.
- Feature 050 v2 image staging now reports the failed image role and a closed,
  redacted pull-failure class through terminal results and status replay without
  retaining Docker output; v1 staging remains unchanged.
- `sb apply --project-dir` / `apply_config` now reconcile WordPress core itself:
  a pinned `wpVersion` is installed exactly (`wp core update --version=<pin>
  --force`, upgrade or downgrade) and an UNPINNED project is moved to the
  current release, each followed by `wp core update-db` (`--network` on
  multisite). Core lives in the bind mount and survives every container
  recreate, so editing or deleting a pin previously changed nothing about a
  running instance. Non-fatal: a failed update warns and leaves the site on its
  current core. Reported as `wp_core: {from, to, changed}`.
- The version-drift warning on `ensure` now points at `./sb apply` (which
  reconciles both pins in place) instead of telling the operator to delete and
  recreate the instance.

### Docs
- `wpVersion` is documented as an EXACT build, not a version line: `"7.0"` is
  the 7.0.0 release and never tracks 7.0.4. Leave it unset unless one specific
  build is required; the `bug-repro` and `sandbox-cli` skills now say so at the
  point where a reported stack gets transcribed into config.
- Corrected the stale server/pin table in `docs/sandbox-config-reference.md`:
  `wpVersion` never enters an image tag on ANY server — every stack downloads
  core in-container.

## [0.2.2] — 2026-08-13

### Fixed
- Remote resource observation now converts a client-side SSH timeout into
  structured `timed_out` partial evidence instead of leaking a traceback or
  retrying an ambiguous probe.

## [0.2.1] — 2026-08-13

### Fixed
- Feedback list date filters now return RFC 3339 strings in JSON response
  receipts instead of leaking internal `datetime` objects to the encoder.
- Detached `job-start --json` acceptance is flushed as one complete line after
  durable acceptance, while replay-safe request guidance treats missing output
  as unknown rather than success.

## [0.2.0] — 2026-08-13

### Added
- Durable, owner-only workspace identity and migration index with byte-preserved
  legacy metadata, checkout-independent CLI/MCP controls, and plan-bound migration.
- WordPress PHP-extension requirements, deterministic image/package planning,
  four-plane verification, and rollback-safe apply behavior.
- Secret-redacted feedback detail/export/retention controls and conservative
  workspace-aware resource ownership diagnostics.
- A confirmation-gated `remote docker-pool` transaction that backs up and
  validates Docker daemon configuration, restarts Docker, recovers previously
  running containers, and reports only bounded host-capacity evidence.
- Restart-state-backed, confirmation-gated recovery for containers stopped by an
  interrupted Docker-pool transaction.
- A read-only `remote domains` inventory combining instance-registry URLs with
  Sandbox-owned Caddy routes without returning login tokens or route contents.

### Changed
- Remote job and workspace protocols now use canonical project identity, durable
  acceptance receipts, and strict top-level response envelopes.
- Remote deployment and hosting preserve exact nested source roots and immutable
  source provenance.
- Agents must verify local and installed remote revisions before depending on a
  changed CLI/MCP protocol.
- Remote revision receipts now cover every shipped CLI, service, workspace, and
  MCP Python source instead of a small proxy subset.

### Security
- Destructive restore requires explicit confirmation.
- Workspace migration is metadata-only and cannot authorize workspace destruction,
  network cleanup, or ambiguous ownership adoption.

### Fixed
- `job-list --active-only` now applies the active-lifecycle predicate before the
  bounded page, preventing older active jobs from disappearing behind newer
  terminal records.

## [Unreleased] — v1.0.0 target

### Fixed
- Local `job-status --json` now returns a stable `job_not_found` receipt with
  an explicit configured-remote retry hint instead of leaking a registry traceback.
- Confirmed remote provisioning now keeps an owner-only, redacted milestone
  journal and exposes incomplete prior attempts in the next plan instead of
  leaving a receipt-less update opaque.

### Added
- `./sb smoke` — self-test subcommand: boots a fresh instance, verifies WP + REST, tears down.
- `./sb doctor` now audits credential state (FluentBoards reachability, GitHub org set, `.env.local` permissions).
- `./sb doctor` now audits domain/proxy drift: Caddyfile readable inside the proxy container, and configured domain == Caddyfile route for every instance.

### Fixed
- Proxy compose mounts `runtime/proxy` as a directory instead of bind-mounting the
  Caddyfile as a file. The file mount pinned an inode; `regen_caddyfile()` replaces
  the file, so the running container lost `/etc/caddy/Caddyfile` and every
  `caddy reload` failed — `domains setup` reported "proxy container did not start"
  while the container was up, and new instances silently fell back to
  `http://localhost:<port>`.
- `proxy_apply()` self-heals: a failed hot reload now force-recreates the proxy once
  before reporting failure, and surfaces the real stderr instead of guessing at Docker.
- Secure-at-create rollback pops `tld` alongside `domain` and drops the orphaned
  Caddy route, so a failed proxy step no longer leaves an unrepairable half-state.
- `domains setup` wires new routes before deciding each site's URL, so freshly
  assigned domains reach WP's `siteurl`/`home` instead of staying on localhost.
- Snapshot database capture and restore now stream through host-owned `0600`
  files instead of bind-mounting snapshot directories, avoiding remote
  `Permission denied` without chowning paths to MariaDB's `mysql` UID or
  weakening global permissions.

---

## [0.1.0] — 2025-06 (per-project rewrite)

First feature-complete release. All major subsystems rewritten to the
per-project model: one `cd` + one `./sb init` gives any WP plugin repo
a live stack, isolated test DB, and a single registered MCP server.

### Added
- **Per-project config loader** — walks up from `project_dir` to find
  `sandbox.config.json` / `.wp-env.json`; deep-merges `.override.*`.
- **On-disk instance registry** (`runtime/registry.json`) — maps project
  root → instance (ports, server, version pins). `flock`-guarded writes;
  survives process restart. `registry_get/put/list/remove` API.
- **`ensure_instance(project_dir)`** — create-if-missing boot cycle:
  picks free ports, generates compose, boots, installs WP, wires plugins
  from the project config, records in the registry. Idempotent.
- **Single MCP server** (`sandbox mcp` / `./sb mcp`) — one registration
  replaces per-instance `sandbox-<name>` servers. Every tool takes a
  required `project_dir`; `ensure_instance` tool exposed.
- **External PHP test harness** — sparse-clones `wordpress-develop`
  tests at the instance's WP version, downloads phpunit 9 + polyfills,
  creates an isolated `wp_tests` DB. `./sb test` + `run_tests` MCP tool.
- **`./sb init`** — scaffold `sandbox.config.json` (or convert
  `.wp-env.json`), boot instance, provision test harness in one command.
- **Version knobs** — `phpVersion`/`wpVersion` in config resolve to
  server-aware image tags (apache, nginx-fpm, lsphp). WP CLI image
  follows the PHP pin.
- **npm / Homebrew distribution** — `@alimuzzaman/sandbox` package +
  `bin/sandbox.js` shim + `packaging/homebrew/sandbox.rb` formula.
- **`docs/sandbox-config-reference.md`** — full schema reference.
- **Web dashboard** (`./sb web`) — instance list, focus/server/start/
  stop/restart, per-project pointer for new instances.
- **Curses TUI** (`./sb dashboard`) — keyboard-driven instance manager.

### Changed
- Central `projects:` catalog removed; `./sb projects|pick|use|add` gone.
  Old code preserved at commit `25fc409` for reference.
- `instance create` removed from CLI (now `./sb init` per-project).
- `focus_set` / `focus_resolve` tools removed from MCP surface.
- README and CLAUDE.md rewritten to the per-project model.

### Fixed
- `instance delete` now cleans the registry entry (no more stale
  "ready" records pointing at deleted stacks).
- `cmd_update` / `cmd_doctor` / `cmd_status` re-pointed to the registry
  (no longer die on `main` not being in the catalog).
- `pretty permalinks` — `AllowOverride All` patch already in compose.
- Symlink depth — plugins land at `wp-content/plugins/<slug>` (depth 1).
- Bind-mount path — arbitrary-root plugin projects get their own mount
  so absolute symlinks resolve inside the container.
