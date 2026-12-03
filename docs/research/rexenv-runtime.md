# RexEnv as the default WordPress runtime

Design note, phase 1. 2026-12-03, branch `feat/rexenv-default-runtime`, base
`origin/latest` 136e78d8.

Owner decision (2026-12-03): RexEnv becomes Sandbox's default runtime for WordPress
sites, and Sandbox must run without Docker. Docker stays for CI (`sb ci run`/act) and
as an explicit per-site fallback.

Prior art read for this note:
- `docs/audits/2026-10-27-sandbox-review/rexenv-provider-fit.md` (feature fit, ingress
  and port constraints);
- the unmerged `specs/071-miu-rexenv-integration` on `feat/miu-rexenv-integration` (ownership map, snapshot
  gates, v0.9.7 source checks);
- xspeed-dev-setup `f993f67`: `stacks/wp-site/rexenv-site`, `select-backend.py`,
  `rexenv-lay`, the `xs-rexenv-*` units;
- `.scratch/xspeed-dev-setup/native-stacks/PLAN.md` and the Dec 2 canary handoff;
- the parity inventory on `feat/qa-testing-parity` (`docs/research/qa-testing-parity.md`).

This note changes nothing by itself. Some of its decisions change written rules (see
"Rules this changes"), and those need the owner.

## 1. Runtime abstraction

Today every WordPress instance runs on Docker Compose, except the legacy
`server: herd` branch, which is spread over about 60 `_is_herd_instance` checks. The
newer seam is `RuntimeService` with a `RuntimeBackendRegistry` keyed by
(kind, mode, adapter) (`sandbox/application/context.py:895`,
`sandbox/runtimes/registry.py`). The WordPress commands themselves still call core
primitives (`compose()`, `wpcli()`, `exec_compose`) directly.

Design:

- **One persisted field per instance: `runtime: docker | rexenv`.** It lives in the
  instance block (`_build_instance_block`) and the registry entry. A block without it
  means `docker`, so every existing instance reads as Docker. `server` keeps meaning
  the web tier (`nginx | apache | litespeed`); `herd` stays the legacy native value
  and is not touched.
- **One predicate,** `instance_runtime(name)`, beside `_is_herd_instance`. No other
  code reads the field.
- **Route at the primitives, not at every command.** `compose()`, `wpcli()`,
  `exec_compose()`, the `exec` service path, `compose logs` and the data commands
  first ask `instance_runtime`. A RexEnv instance goes to the RexEnv backend. An
  operation the backend does not support returns `unsupported_capability` with a safe
  alternative (`sandbox/runtimes/wordpress.py` `SAFE_ALTERNATIVES`). It never falls
  back to Docker.
- **Backend registration.** A new mode `owned_native` (config spelling
  `owned-native`), isolation level `dedicated_host_user`, adapter `rexenv`,
  registered in `RuntimeBackendRegistry` and `RUNTIME_DECLARATIONS` as
  `implemented_unproven` until the xspeed-dev live suite passes. It is not
  `incumbent_native` (Sandbox owns the instance) and not `managed_native` (no
  container boundary).
- **Modules** (new, feature-owned):

  | Module | Owns |
  |---|---|
  | `sandbox/runtimes/rexenv/client.py` | Fixed `rex --json` argv through the helper; parses replies at the boundary. |
  | `sandbox/runtimes/rexenv/records.py` | Instance ↔ site binding: `site_id`, native domain, aliases, generation, docroot. Written before create, as `rexenv-site` does. |
  | `sandbox/runtimes/rexenv/adapter.py` | ensure, apply, start, stop, status, destroy. |
  | `sandbox/runtimes/rexenv/execution.py` | wp-cli, eval, exec, composer, PHPUnit: one bounded bridge. |
  | `sandbox/runtimes/rexenv/snapshots.py` | DB export/import plus uploads archive. |
  | `tools/rexenv-helper/sandbox-rexenv-helper` | Root-owned helper installed on the host; fixed verbs only. |

### Command map

| Command | Docker today | RexEnv |
|---|---|---|
| create (`init`, `ensure --create`) | render compose, `compose up`, `wp core install` in the wpcli container | record first, then `rex site create <native> --type wordpress --php <v> --db <engine>`; link the plugin checkout into `wp-content/plugins/<slug>`; write mu-plugins, constants and the admin user through wp-cli |
| start (`up`, resume) | `compose up -d` | `rex site start <native>` (serving only; the instance's services keep running) |
| stop (`down`, suspend) | `compose stop` | `rex site stop <native>`. Never `rex stop` or any instance-wide stop |
| delete (`instance delete`) | `compose down -v`, remove files | `rex site delete` only when the observed `site_id` matches the record, re-list to confirm, then drop the record |
| apply | regenerate compose, recreate | PHP pin: `rex site php`; constants: `wp config set`; web-tier change: recreate (as `net.py` already treats docker↔herd) |
| exec | one-off `compose run` of the `wp` service, label sweep | helper `exec`: `runuser` to the instance user, `systemd-run --scope` in the instance slice, `env -i` with a fixed environment, cwd = docroot, `timeout -k`; cessation = kill the scope's cgroup |
| wp-cli, eval | `compose exec wp` / `compose run wpcli` | helper `wp`: the site's PHP binary plus Sandbox's pinned wp-cli phar, same bridge as exec. `rex wp` (plugin/theme/user only) is not enough |
| db (`dump`, `restore`, reset) | wpcli `db export/import/reset` in a container | wp-cli `db export/import/reset` through the bridge |
| logs | `compose logs` | the site's PHP and nginx logs from the instance data root, bounded reads through the helper |
| routes and hosting (`deploy --ensure --expose`) | front door → the instance's published port | front door → the instance's nginx on loopback, Host = the public name added with `rex site domains --add-alias` |
| snapshot, restore, reset | `wp db export` + uploads tar (`sandbox/commands/data.py:41`) | the same two artefacts through the bridge, so a snapshot moves between runtimes |
| secrets injection | env → `WORDPRESS_CONFIG_EXTRA`; licensing JSON in mu-plugins | literal `wp config set`, as `_pin_wp_constants_in_config` already does for OpenLiteSpeed; licensing JSON written `0640`, group = instance group |
| PHP version | image tag per version | `rex site php <v>` from RexEnv's own builds |
| web server | apache, nginx, litespeed images | `rex site create --server nginx|apache|openlitespeed|frankenphp`. The fork's Linux catalog lists nginx 1.30.4, Apache 2.4.69, OpenLiteSpeed 1.9.3 and FrankenPHP 1.13.3 (`binaries.rs`), but the README and a comment in `core/sites.rs:103` say Linux has no Apache. The pilot settles it on the pinned build; until then only nginx is offered |
| mail | Mailpit container | the instance's own Mailpit (SMTP 11025, API 18025 inside the namespace) |
| status | `compose ps` | `rex --json site info` plus an HTTP probe through the instance's nginx |

## 2. Docker use outside CI

| Area | Docker primitive | Without Docker |
|---|---|---|
| WordPress lifecycle, wp-cli, exec, data, logs, dash restart, snapshots, tests | `compose up/exec/run/logs`, volumes | RexEnv backend (section 1) |
| Exec reaper (`sandbox/jobs/exec_reaper.py`) | label sweep of `docker ps` | a sweep of `sandbox-rexenv-exec-*.scope` units in the instance slice |
| `run_tests` (`core/_tests.py`) | `compose exec db`, `compose run` composer/phpunit | composer and PHPUnit through the exec bridge; the WP test database is a second database in the instance's engine |
| Clean-URL proxy (`core/_domains.py`, `tools/proxy-helper.sh`) | Caddy container on `127.0.0.77` | not used for RexEnv instances; local URL in section 6, public URL through the front door |
| Remote front door | Caddy container (`front_door: caddy`) or host nginx | a Docker-less host uses `front_door: nginx`. xspeed-dev already does |
| PHP extension images (`php_extensions/`) | `docker build` child images | dropped for RexEnv: observe the extensions RexEnv's PHP has; a missing one means the Docker fallback |
| Object cache services (parity branch) | Redis/Memcached containers | the instance's Redis. Memcached: Docker fallback |
| Server-config fragment validation (`server_config/gateway.py`) | `--network none` validation containers | out of scope at first; fragments stay Docker-only |
| Plugin check lanes (`plugin_check/runner.py`) | `compose run` of a throwaway WordPress | out of scope at first; stays Docker |
| Resources and cleanup (`resources/`, `workspace_teardown.py`) | Docker kinds: images, containers, volumes, networks, buildx | add a `rexenv_site` kind (docroot bytes, database bytes) owned by an instance record; workspace teardown deletes the workspace's recorded sites |
| Network ranges (`remote_network/`) | Docker subnets | not used by RexEnv instances (inert) |
| Host inventory (`remote_runtime/host_inventory.py`) | `docker stats` | adds the instance slice's `memory.current`, `memory.events` and CPU from cgroupfs |
| Hosted stacks (`sb host`): edge, mail bridge, `sandbox-login` gate, `wordpress` stub, records, lifetime reaper, destroy, heal | Compose projects | native hosting targets (section 6a) |
| Signed and staged images, shared local-image bundles | `docker image`, buildx | Compose targets only; a native target has no image |
| Notes, mockups, Infisical, the Docker Hub stacks that stay | Compose | stay on Docker until each moves on its own |
| Daemon preflight (`docker_daemon_preflight`, `_docker_preflight`) | `docker version` | skipped for a RexEnv instance; a Docker-only command without Docker says `docker_unavailable` |

"Runs without Docker" means: on a host with no `docker` binary, the WordPress
workspace flow works (create, status, wp, exec, test, snapshot, restore, logs, delete,
remote ensure and expose on an nginx front door), a native hosting target applies,
follows, shares, reaps and destroys (section 6a), and every Docker-only command
refuses with one typed message instead of a traceback.

## 3. Selection rule

Precedence, first match wins:

1. **A persisted instance keeps its runtime.** Ordinary operations never change it
   (the existing `runtime_mode_change` refusal in `runtime_service.py`).
2. **Explicit per-site choice:** `sb init|ensure --runtime docker|rexenv`, or the
   project's `wordpressRuntime.mode` (`compose` = Docker), or a machine per-project
   override.
3. **Machine default:** `controller.local_runtime` gains `rexenv`
   (`docker | rexenv | none`). The shipped default becomes `rexenv`.

A RexEnv selection on a machine without a Sandbox RexEnv instance installed refuses
before any effect, naming both ways out (install the instance, or `--runtime docker`).
"Installed" means a durable install receipt, not a live health check, so a RexEnv
outage refuses instead of quietly creating a Docker site. The chosen runtime and its
source (`default | project_requirement | machine_override | persisted`) are recorded
in the instance block and shown by `sb status`.

Docker fallback stays for: web tiers not yet proven on RexEnv, Xdebug (no Linux
build), PHP extensions RexEnv lacks, Memcached, plugin-check lanes, server-config
fragments, wake-on-request, and code that must not share a Unix user and database
root with other workspaces (section 5).

## 4. Migration

Existing Docker instances stay as they are. Nothing converts them: not `ensure`,
`apply`, `deploy --ensure`, a Sandbox update or a default change. Moving one is an
explicit recreate: `sb snapshot`, delete, create with `--runtime rexenv`, `sb restore`.
That works because a snapshot is a database dump plus an uploads archive on both
runtimes. Remote deploy trees follow the same rule.

## 5. Isolated RexEnv instance

### What RexEnv allows (fork source at `b2d538c5`, plus `56fcd2f0` on `xs/public-alias`)

- Every service port is a compile-time constant: MySQL 13306, MariaDB 13307, Postgres
  15432, Redis 16379, Mailpit 11025/18025, nginx 18088, PHP-FPM `97<major><minor>`,
  FrankenPHP 8200, Apache 8300, OpenLiteSpeed 8400, DNS 15353, web UI 9443-9445. Only
  the edge ports are settings, and only before the first site exists
  (`core/edge_ports.rs:31`). There is no port offset.
- WordPress sites connect as database `root` with an empty password over TCP
  `127.0.0.1:<port>` (`core/wordpress.rs:4598`, `:4290`). On a shared loopback, any
  local user can reach any instance's databases.
- `rexenv --headless-setup` writes host-wide names: `rexenv-headless.service` and
  `/etc/sudoers.d/rexenv-headless` (`platform/linux/headless_rules.rs:29,40`). Running
  it for a second user overwrites Miu's.
- The root edge `rexenv-edge.service` is host-wide. An instance that sees its unit
  file uses it, whatever its own edge ports (`platform/linux/mod.rs:865-867`).
- Per-user parts are already separate: data root `~/.local/share/rexenv`
  (`XDG_DATA_HOME` moves it), the CLI socket (`0600`, `REXENV_CLI_SOCKET`), sites
  under `~/rexenv/Sites`, one PHP-FPM pool per PHP minor (`pm.max_children = 10`).
- No cgroup or memory limit support of its own.
- `/usr/bin/rexenv` and its in-app `dpkg` updates are shared by every user.

So port offsets in the fork would not isolate the databases. A network namespace
gives the instance its own loopback, and the fixed ports then collide with nothing.

### Recommended setup (needs the owner's go-ahead to install)

| Piece | Value |
|---|---|
| Unix user and group | `sandbox-rex`: system user, no login shell, no sudo, home and data root `/var/lib/sandbox-rexenv` |
| Service | `sandbox-rexenv.service`, written by Sandbox's installer, never by `--headless-setup`. `User=sandbox-rex`, `RuntimeDirectory=`, `PrivateTmp=yes`, `InaccessiblePaths=` the host-wide RexEnv edge unit, sudoers file and `/etc/rexenv` |
| Slice | `sandbox-rexenv.slice` with `MemoryHigh`, `MemoryMax`, `CPUQuota`, `TasksMax` (proposed 3 GiB / 4 GiB / 200% / 4096; owner decides) |
| Network | named netns `sandbox-rexenv`, a veth pair on a private /30, NAT for outbound. An nft table `sandbox_rexenv` lets the namespace reach the internet and the host only on 80/443 (the front door, for WordPress self-requests); it drops everything else to the host, RFC1918 and metadata addresses. xCloud's MySQL `*:3306` and Redis `*:6379` and Miu's loopback services are unreachable from it |
| Binary | a pinned copy of the fork build under `/opt/sandbox-rexenv/<version>/`, so a Miu update does not change Sandbox's runtime (pilot: the app runs from there and its self-update is off) |
| Helper | `/usr/local/libexec/sandbox-rexenv-helper`, root-owned, fixed verbs: `rex <allowlisted argv>`, `wp`, `exec`, `logs`, `file-put` (mu-plugins, licensing), `site-sweep`. It runs work as `sandbox-rex` inside the namespace as a transient unit in the slice. Domains outside `sb-*.rex` are refused. Sudoers grants the Sandbox user this helper only |
| Records | `/var/lib/sandbox-rexenv/records/<native>.json`: instance, workspace, `site_id`, generation, aliases. Written before create; delete needs a `site_id` match (the `rexenv-site` pattern) |
| Plugin source | the deploy tree gets an ACL read grant for `sandbox-rex` on that tree only; nothing else under the Sandbox user's home is readable |

Nothing here touches Miu's user, unit, slice, sites, sockets or binary.

The instance's sites share one database root, one PHP pool per version and one
Unix user. Sites of different workspaces can read each other's databases and files.
Docker gave each instance its own database container, so this is weaker between
workspaces, and much stronger against Miu and the host.

## 6. URLs and ingress

- **Public or tailnet name** (`deploy --ensure --expose`): the nginx front door
  proxies to the namespace's veth address, port 18088, with `Host` = the public name
  and `X-Forwarded-Proto: https`. The name is added with
  `rex site domains <native> --add-alias <name>` (`56fcd2f0`), which changes only
  nginx `server_name`. An unknown name gets RexEnv's 421 (`b2d538c5`).
- **Self-requests** (wp-cron, REST loopback, xSpeed preload) to the public name leave
  the namespace and come back through the front door on 443.
- **A site with no public name** (a local `ensure` inside a job): home is
  `http://<native>:18088`, and the helper keeps a hosts file mounted into the
  namespace that maps each native name to `127.0.0.1`. Sandbox's own probes
  (`visit`, `http_fetch`, status) reach it through the veth address with that Host.
  This is a pilot item; if it fails, every RexEnv site on a server gets a front-door
  name.
- RexEnv's own Caddy edge, CA and `.rex` DNS route are not used.
- Multisite stays out at first: RexEnv refuses URL-rewriting flows when its edge is
  off 443 (prior audit), and the front-door model needs its own check.

## 6a. Hosting without Docker

Input from the xspeed-dev-setup native thread (`native-default-1203/GATE0.md`,
finding 5): a "native" full stack still runs four Docker stubs (`edge`, `mail`,
`gate`, `wordpress`), because `sb host` only hosts Compose projects
(`docs/remote-hosting.md`, "Managed Compose hosts"). So a Docker-free host needs a
native hosting target, not only a WordPress runtime.

Design: a hosting environment declares `runtime: native` in `sandbox.hosting.yml`.
Its services are one of three kinds, each supervised without Docker:

| Today (Compose service) | Native kind | Supervisor |
|---|---|---|
| `wordpress` stub (exists for `attach.sh`, autologin, `$wordpress` sign-in, `sb host exec`) | `rexenv-site`: a site in Sandbox's RexEnv instance, created and deleted by the RexEnv provider | RexEnv; `sb host exec <target> wordpress` goes to the helper's exec bridge |
| `edge` (nginx container routing the Hub and WordPress hosts) | `nginx-edge`: the stack's own edge template, rendered with upstream addresses (loopback ports, unix sockets, the RexEnv veth address) instead of Compose DNS names | `sandbox-host-edge@<target>.service`: the host's nginx binary with that config, on the target's managed loopback port, `DynamicUser`, in a hosting slice |
| `gate` (`sandbox-login`) | `login-gate`: the same stdlib runtime file (`login_service/runtime.py`), unchanged | `sandbox-login@<target>.service`, `DynamicUser`, token records on its `RuntimeDirectory` tmpfs, loopback port = target port + 3000, as today |
| `mail` (socat bridge to Mailpit) | dropped: WordPress mails to the RexEnv instance's own Mailpit; other services get an `upstream` entry | none |
| a service someone else runs (the native Hub units from the setup repo) | `upstream`: a declared loopback port or unix socket Sandbox routes to but does not start | its owner; Sandbox only probes health |

What stays the same: the front door route file, hostnames, Cloudflare and zone
coverage, share links, noindex headers, the target lease and apply lock, and the
lifetime record. The record keeps its key (`compose_project_for(project,
environment)`), so the reaper and `stack reap` find native targets by the same name.

What changes, each behind the target's `runtime`:

- **apply:** render units and configs, `systemctl start`, then health-probe each
  loopback port; no image, no `compose up`. Blue-green runs `@blue`/`@green` unit
  instances on alternating ports; a `rexenv-site` is shared, as the setup plan made
  the `wordpress` service shared.
- **destroy and the lifetime reaper** (`hosting/destroy.py`,
  `hosting/lifetime/reaper.py`): stop and remove the target's units, delete its
  recorded RexEnv sites (`site_id` match), remove route files. They write the same
  manifest intents first. `hoststore.py` stays stdlib-only and Python 3.8.
- **heal** (`hosting/heal.py`): restart a failed unit instead of `docker start`, with
  the same storage-floor check.
- **status, logs, host inventory:** `systemctl show` and `journalctl -u` with bounded
  output, plus the slice's cgroup counters.
- **follow:** a source move reruns the WordPress installer through the exec bridge,
  as the setup plan's `init.sh` did in the `wordpress` service.

Compose targets keep working unchanged on hosts that have Docker. This is the
largest part of the work, and it starts only after the WordPress provider passes its
live suite.

## 7. Test strategy on xspeed-dev

All runs go through `sb job-start --remote xspeed-dev` with a finite `--timeout` and a
replay-safe `--request-id`. None runs on the Mac.

1. **Unit and contract tests** on the staged branch source: selection precedence,
   persisted-runtime refusal, record-first create, `site_id` match before delete,
   helper argv grammar and refusals, and the primitive routing (a RexEnv instance
   never reaches `compose()`). Fakes replay recorded `rex --json` replies.
2. **Helper tests without root:** the helper runs against a fake `rex` and fake
   `runuser`/`systemd-run` in a temporary root.
3. **No-Docker test:** the WordPress flow with `docker` absent from `PATH` and
   `SANDBOX_LOCAL_RUNTIME=rexenv`; any Docker call fails the test.
4. **Live acceptance** (only after the owner approves installing the instance):
   `tests/live_rexenv_acceptance.py` as a durable job. Create two sites; wp-cli, eval,
   exec and PHPUnit; a timed-out exec leaves no process in the slice; snapshot,
   restore and a cross-runtime restore; logs; PHP switch; delete; an unknown Host gets
   RexEnv's 421; the two sites do not see each other's files; the slice's `MemoryMax`
   holds. Miu non-interference: Miu's sites answer the same before and after, and
   `miu.slice` `memory.events` does not climb during the run.
5. **Native hosting** (section 6a), after step 4: a disposable WordPress-only target
   and then a full target with the gate and an `upstream` Hub, on fresh admitted
   names: apply, share link, follow, blue-green, destroy, reaper, heal, with
   `docker ps` showing no container for the target.
6. The required repo gates (`sb selftest` shards) as a durable job before each push.

The remote control service keeps running the installed revision until the owner
approves `sb remote service migrate`. Until then, live tests run the staged branch
source inside the job (`sb ensure --local` on the host), as the parity branch did.

## 8. Out of scope at first

- Generic Compose projects, signed and staged images, Notes, mockups, Infisical, CI.
- Moving the Hub itself off Docker: the native Hub units belong to the setup repo;
  Sandbox routes to them as an `upstream`.
- Apache and the other non-nginx tiers until proven, Xdebug, PHP extension builds,
  Memcached, Redis TLS/Sentinel/Cluster.
- Server-config fragments on RexEnv's nginx (the parity branch owns fragments).
- Plugin-check lanes, wake-on-request idle stop, the Credential Vault.
- macOS and Windows: there the RexEnv desktop app owns `:443` and the `.rex` route
  for its single user. A Mac controller keeps Docker or stays remote-only.
- Converting existing Docker instances, and removing Docker from xspeed-dev.
- Multisite (RexEnv refuses URL rewriting off its own edge; section 6).

## Rules this changes

- `CLAUDE.md`/`AGENTS.md` "Clean URLs default to Docker/Caddy" and
  `docs/clean-url-default.md` say Compose is the default runtime and native runtimes
  are opt-in. Constitution principle VI treats changing the default path as removal,
  needing parity evidence and explicit approval.
- `docs/native-runtime-isolation.md`: "Sandbox keeps Compose as the default WordPress
  runtime".
- `normalize_wordpress_runtime` forces Compose unless a machine override names a native
  mode.

## Implementation slices (phase 2)

Each slice is one commit with its tests, run on xspeed-dev through
`sb job-start --remote xspeed-dev`. Slices 1-3 have no effect on any host.

1. **Selection and seam.** `runtime` field, `controller.local_runtime: rexenv`,
   `--runtime`, `owned_native` registration as `implemented_unproven`,
   `instance_runtime()`, primitive routing that refuses for RexEnv instances. The
   default stays `docker` in this slice. Docker behaviour is unchanged.
2. **Client, records, helper.** `rex` client, record store, the root helper and its
   argv grammar, the instance installer script (written, not run). Fake `rex` tests.
3. **Lifecycle and execution.** create, start, stop, status, apply, delete; wp-cli,
   eval, exec, composer, PHPUnit through the bridge; the scope sweep.
4. **Data.** snapshot, restore, db, logs, mail, licensing and constants.
5. **Install and live suite** (go-ahead needed): install the instance on xspeed-dev,
   run section 7 step 4, record evidence, mark the adapter adoptable.
6. **Remote and resources.** `deploy --ensure --expose` to RexEnv, the remote
   creation receipt for `owned_native`, resource inventory and workspace teardown.
7. **Native hosting** (section 6a), in its own sub-slices: target model and records,
   gate and edge units, apply and destroy, reaper and heal, follow and blue-green.
8. **Default flip and docs.** The shipped default becomes `rexenv`, the rule texts
   above change, the no-Docker test joins the gates. Only after 5 and the owner's
   approval of the rule change.

Slice 1 touches `sandbox/core/_instances.py`, `_docker.py` and
`sandbox/application/context.py`, which `fix/exec-wordpress-kind` and
`feat/qa-testing-parity` also edit; the edits there stay to a call to
`instance_runtime()` at each primitive.

## Open questions for the owner

1. **Network isolation.** Recommended: the instance in its own network namespace
   with veth, NAT and an nft table (section 5); no fork change for ports. The
   alternative is a port offset in the fork plus nft owner-match rules, about 2-3
   days of Rust and a `.deb` pipeline, and every database still listens on the
   shared loopback. Which one?
2. **Names and limits.** User `sandbox-rex`, data root `/var/lib/sandbox-rexenv`,
   `sandbox-rexenv.slice` at MemoryHigh 3 GiB, MemoryMax 4 GiB, CPUQuota 200%,
   TasksMax 4096. The host has 23 GB; `miu.slice` is at 12/14 GiB (GATE0 finding 1).
   Approve or give numbers.
3. **RexEnv build.** Recommended: Sandbox's own pinned copy of the fork build
   (`56fcd2f0`, public aliases and the 421 block) under `/opt/sandbox-rexenv/`, with
   self-update off, so Miu's updates don't move it. Or share `/usr/bin/rexenv` with
   Miu and update both together?
4. **Machines with no Sandbox RexEnv instance** (a Mac with local Docker). Recommended:
   the default is `rexenv` where the instance's install receipt exists, otherwise
   `docker`, recorded as the instance's selection source. The strict alternative
   refuses every new instance there until `--runtime docker` or an install.
5. **Trust between workspaces.** All RexEnv workspaces share one Unix user, one
   database root (empty password, namespace loopback only) and one PHP pool per
   version (10 workers). Workspaces can read each other's data. Accept for the first
   release, with `--runtime docker` for code that needs separation?
6. **Rule changes.** Amend the clean-URL default rule (`CLAUDE.md`, `AGENTS.md`,
   `docs/clean-url-default.md`), `docs/native-runtime-isolation.md` and the
   principle VI reading, once slice 5's evidence exists?
7. **Install go-ahead** for xspeed-dev: user, unit, slice, namespace, nft table,
   helper and sudoers line (slice 5), through the orchestrator.
8. **Native hosting scope.** Section 6a is about as large as the WordPress provider.
   Keep it on this branch after slice 6, or give it its own branch and thread?
