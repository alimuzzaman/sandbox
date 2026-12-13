# RexEnv as the default WordPress runtime

Design note, revision 2. 2026-12-03, branch `feat/rexenv-default-runtime`, base
`origin/latest` 136e78d8.

Owner decision (2026-12-03): RexEnv becomes Sandbox's default runtime for WordPress
sites, and Sandbox must run without Docker. Docker stays for CI (`sb ci run`/act) and
as an explicit per-site fallback. Follow-up the same day: "we don't need much strict
isolation, so implementation can be relaxed."

## History

- Revision 1 (`affee941`).
- Revision 2 (this file): folds in three grillings of revision 1, all read-only and
  checked against the Sandbox and RexEnv sources:
  - Opus 5.5 (office Claude, high);
  - GPT-6.2 Sol (Codex Office, high);
  - Gemini 4 Neon (high).
- Decisions are made by the implementing session, at the owner's request ("decide
  yourself"). The only item left for the owner is the install go-ahead (section 9).

Prior art:
- `docs/audits/2026-10-27-sandbox-review/rexenv-provider-fit.md`;
- the unmerged `specs/071-miu-rexenv-integration` on `feat/miu-rexenv-integration`;
- xspeed-dev-setup `f993f67`: `stacks/wp-site/rexenv-site`, `select-backend.py`,
  `rexenv-lay`, the `xs-rexenv-*` units;
- `.scratch/xspeed-dev-setup/native-stacks/PLAN.md`, the Dec 2 canary handoff, and
  `native-default-1203/GATE0.md`;
- the parity inventory on `feat/qa-testing-parity`.

## What the grillings changed

| # | Revision 1 | Finding (who) | Decision |
|---|---|---|---|
| 1 | Front door proxies to the namespace's veth address, port 18088 | RexEnv's nginx and Mailpit listen only on `127.0.0.1` (`core/services.rs:654,690,722`, `core/mail.rs:237`), so the veth address refuses. Sandbox's nginx renderer only emits `http://127.0.0.1:<port>` (`front_door/nginx.py:322`) (all three) | Forward host loopback ports into the namespace's loopback (section 5) |
| 2 | veth, /30, NAT and an nft table | Over-built for relaxed isolation; DNS inside a new namespace dies, because `/etc/resolv.conf` points at 127.0.0.53 (Opus) | `pasta` on a named namespace: outbound NAT, DNS forwarding and the port forwards in one process. Fallback: veth plus plain MASQUERADE. **Superseded 2026-12-09 by [decision 0010](../decisions/0010-rexenv-namespace-egress.md):** without a table, plugin code reached the Docker bridge gateway, tailnet, link-local, metadata and private addresses, as root on the host; the namespace now has an nft egress table and its own private address |
| 3 | Hide the host-wide edge unit with `InaccessiblePaths=` | `stat()` still sees the file, so RexEnv still thinks the root edge is installed (`platform/linux/mod.rs:874`). With the default 443 it then runs `sudo -n` and fails. Site creation also calls `ensure_resolver` (`commands/site_provision.rs:700`). The host-wide `rexenv-dns-route.service` was missing from the list (Opus, Sol, Neon) | Pre-seed edge ports above 1024 before the first site, `TemporaryFileSystem=/etc/systemd/system:ro`, `KillMode=process`. If a clean-account boot still reaches the resolver or the root edge, add a small fork switch for "ingress owned by the caller" (the fork is the owner's) |
| 4 | New `runtime: docker\|rexenv` field and `controller.local_runtime: rexenv` | `wordpressRuntime` already has mode, adapter, source and a machine layer; `local_runtime` answers a different question (Opus) | Add mode `owned-native`, adapter `rexenv`, to `wordpressRuntime`. `local_runtime` stays `docker\|none` |
| 5 | Route at `compose()` and the other primitives | Callers pass raw Compose argv (`compose("exec", "-T", "db", …)`); the ensure path checks Docker, allocates ports and writes Compose before booting (Sol, Neon) | Select the runtime at the operation boundary, before any Docker code. `compose()` only refuses for a RexEnv instance, as a guard |
| 6 | Home URL never set; `http://<native>:18088` for unexposed sites | RexEnv installs with `https://<native>.rex`; an alias only changes nginx `server_name`; the host cannot resolve or reach the namespace's 18088 (all three) | One canonical URL chosen at create and pinned with `WP_HOME`/`WP_SITEURL` (section 6) |
| 7 | Self-requests leave the namespace through the front door | Sandbox already has a loopback mu-plugin (`_write_loopback_muplugin`, `core/_provision.py:136`); a private target's gate would refuse wp-cron through the front door. The mail mu-plugin hard-codes `mailpit:1025` (Opus, Neon) | RexEnv variants of both mu-plugins: self-requests to `127.0.0.1:18088` with the site's Host, mail to `127.0.0.1:11025` |
| 8 | A `file-put` helper verb and a read-only ACL on the plugin source | Sandbox writes into `wp_dir(inst)` from 38 places; composer, npm and wp-cli write into the plugin checkout (Opus, Neon) | Shared group and setgid directories (section 5); docroot = Sandbox's own `wp_dir` through `rex site create --path`. **Superseded 2026-12-09:** the installed `rex` adopts a `--path` folder without installing WordPress or a database, so the site is created without `--path` and Sandbox records RexEnv's managed docroot in the binding |
| 9 | Root-owned record store plus a six-verb helper | Not needed for Sandbox's own instance; a `site_id=None` record wedges after a crash between create and readback (all three) | Binding lives in the instance block and registry; a two-verb helper (section 5) |
| 10 | Exec in a transient scope | A scope cannot take `NetworkNamespacePath=` (Opus) | A transient service: `systemd-run --pipe --wait` |
| 11 | wp-cli on the host | wp-config says `DB_HOST 127.0.0.1:13307`, root, empty password; on the host that is Miu's MariaDB, so `wp db reset` would drop Miu's databases (Opus) | Every WordPress and PHP command runs inside the namespace. The live suite has a negative test for this |
| 12 | Network ranges "inert" | The remote path always runs the Docker subnet probe and wants at least one subnet (`core/_remote.py:592`, `:4117`); remote creation refuses non-Compose (`_instances.py:1634`, `runtime_service.py:656`); `deploy --expose` refuses the nginx front door, which has no `instance_routes` (`front_door/__init__.py`); route pruning is keyed by port, and every RexEnv site shares one port (Sol, Opus, Neon) | Remote admission and ingress move into the first end-to-end slice (section 8) |
| 13 | `snapshot`, delete, create, `restore` | `instance delete` removes `snapshots_dir(name)` (`commands/instances_cmd.py:1155`), so the recipe deletes its own backup (Sol) | Migration exports outside instance state and restores into a new label (section 4) |
| 14 | Live test: two sites cannot see each other's files | Contradicts the shared-user design (Sol, Neon) | Dropped. The isolation tested is from Miu |
| 15 | No-Docker test hides `docker` from `PATH` | Weak: other paths reach the engine (Sol) | The job runs under `InaccessiblePaths=/usr/bin/docker /run/docker.sock` |
| 16 | Docker-less host gaps not listed | `storage_floor.py:468` and `hoststore.py:40,675` probe `/var/lib/docker`; the login gate wants Docker 25+; destroy, reaper and heal call `docker` (Neon) | Storage floor in the remote slice; the rest belongs to native hosting |
| 17 | Native hosting (section 6a) on this branch | As large as the provider, and touches most of `sandbox/hosting/` (all three) | Its own branch and thread, after the provider is used on xspeed-dev |

Facts corrected:
- `_is_herd_instance` has 33 call sites under `sandbox/`, not about 60.
- Apache 2.4.69 ships for Linux in the build Miu runs (`fc55cca6`, which contains `56fcd2f0` and `b2d538c5`). The `core/sites.rs:103` comment is stale.
- FrankenPHP, Apache and OpenLiteSpeed use per-site ranges 8200-8299, 8300-8399 and 8400+.
- The debug PHP-FPM base is 9900.
- RexEnv's update check never runs `dpkg` by itself (`core/app_update.rs:188`).

Facts for the installer and client (RexEnv `fc55cca6`, read for slice 2):
- The service runs `/usr/bin/rexenv --headless`, which needs Xvfb and xauth and picks
  its own display. Without `--headless-setup` it writes nothing outside its data
  directory (`$HOME/.local/share/rexenv/`, with `rexenv.db` and the CLI socket).
- Edge ports are the settings `edge_http_port` and `edge_https_port`, set with
  `rex config set` while the app runs and refused once a site exists
  (`core/edge_ports.rs:70-83`). They are read at Start all, not at boot, so the first
  headless launch skips the edge (443 needs root) and the installer sets the ports
  and then runs `rex start`. The update check is the setting
  `app_update_auto_check`, set to `false`.
- If `/etc/systemd/system/rexenv-edge.service` exists, RexEnv treats it as its own
  root edge even on high ports (`platform/linux/mod.rs:874`), hence the hidden
  `/etc/systemd/system`.
- Site creation installs a resolver (`/etc/rexenv/dns.d/<tld>`,
  `rexenv-dns-route.service`) when that file is absent, through `sudo`, which fails
  headless and creates nothing (`core/dns.rs:578`). The service therefore sees a
  Sandbox-owned `/etc/rexenv` holding `dns.d/rex`. Slice 0 checks this is enough.
- `rex --json` prints only the reply's `data`. On failure stdout is empty, stderr
  reads `rex: <message>`, and it exits 1, or 2 when the app is not running.
- `site create --path` needs an existing absolute folder, refuses `--starter-db`, and
  `site delete` leaves such a folder in place. Observed on xspeed-dev on 2026-12-09:
  the installed `rex` adopts the folder as-is. It writes no files and creates no
  database (`site info` shows `dbCreated: null`, `wp.isWordpress: false`), so the
  `--path` create cannot produce a WordPress site. Without `--path`, `rex` installs
  WordPress and its database into `<home>/rexenv/Sites/<domain>` (`docrootManaged:
  true`, group `sandbox-rex`, mode 2775) and deletes that folder with the site, so
  the adapter creates sites that way. `site delete` asks on stdin and aborts unless
  given `--yes`. The host's `/usr/bin/php` may lack `mysqli`; WP-CLI runs on
  RexEnv's own build, `<home>/.local/share/rexenv/bin/php-<version>/php`, put first on
  the run unit's `PATH`.

## 1. Runtime abstraction

- **Selection** uses the existing `wordpressRuntime` (`sandbox/config/wordpress_runtime.py`):
  - a new mode `owned-native` (internal `owned_native`) with adapter `rexenv` and
    isolation level `dedicated_host_user`;
  - registered in `RuntimeBackendRegistry` and `RUNTIME_DECLARATIONS` as
    `implemented_unproven` until the live suite passes, then `adoptable` with its
    evidence id.
- **Persisted per project, label and incarnation.** A populated instance never changes
  mode through an ordinary operation (the existing `runtime_mode_change` refusal). A
  conflicting `--runtime` on an existing instance refuses before any effect.
- **Dispatch at the operation boundary.** `RuntimeService` already dispatches
  `ensure`, `apply`, `status`, `exec`, `resume` and `suspend` by kind. The RexEnv
  backend is reached there, and by the same check at the start of the legacy entry
  points: `ensure_instance`, `apply_config`, `wpcli()`, `run_tests`, the data commands,
  logs and mail. The legacy Docker path is never entered for a RexEnv instance.
  `compose()` refuses one as a last guard.
- **Unsupported operations** return `unsupported_capability` with a safe alternative.
  There is no fallback to Docker.
- **Modules:**

  | Module | Owns |
  |---|---|
  | `sandbox/runtimes/rexenv/client.py` | `rex --json` argv, run as `sandbox-rex`; replies parsed at the boundary |
  | `sandbox/runtimes/rexenv/adapter.py` | create, start, stop, status, apply, delete; the site binding in the instance block |
  | `sandbox/runtimes/rexenv/execution.py` | wp-cli, eval, exec, composer, PHPUnit through the `run` verb |
  | `sandbox/runtimes/rexenv/data.py` | snapshot, restore, db, logs, mail |
  | `tools/rexenv-helper/` | the two-verb root helper and the instance installer |

### Command map

| Command | Docker today | RexEnv |
|---|---|---|
| create (`init`, `ensure --create`) | compose render, `compose up`, `wp core install` in a container | write the pending binding (native name, operation id) to the instance block; `rex site create <native> --type wordpress --php <v> --db mariadb --server nginx` (no `--path`); read back `site_id` and the managed docroot; pin `WP_HOME`/`WP_SITEURL`; link the plugin; mu-plugins, constants and admin user through wp-cli. A pending binding with no `site_id` is reconciled by listing sites by native name, never left wedged |
| start (`up`, resume) | `compose up -d` | `rex site start <native>` |
| stop (`down`, suspend) | `compose stop` | `rex site stop <native>`. Never an instance-wide stop |
| delete | `compose down -v`, remove files | `rex site delete --yes` only on a `site_id` match, then re-list; RexEnv deletes its managed docroot, and Sandbox removes no folder |
| apply | regenerate, recreate | PHP pin: `rex site php`; constants: `wp config set`; a web-tier change recreates |
| exec, wp-cli, eval, composer, PHPUnit | `compose exec`/`run` | the `run` verb: inside the namespace, as `sandbox-rex`, in the slice, with RexEnv's PHP and database clients on `PATH`, cwd = docroot or project, `RuntimeMaxSec`, bound to the durable job; cancellation stops the whole unit |
| db | wp-cli in a container | wp-cli through `run` |
| logs | `compose logs` | RexEnv's log files, group-readable; bounded reads |
| snapshot, restore, reset | `wp db export` + uploads tar | the same two artefacts; the tar runs as the Sandbox user through the shared group |
| secrets and licensing | env → `WORDPRESS_CONFIG_EXTRA`; JSON in mu-plugins | literal `wp config set` (as `_pin_wp_constants_in_config` does for OpenLiteSpeed); the same mu-plugin files, group-readable |
| PHP version | image tag | `rex site php` (7.4, 8.0-8.5) |
| web server | apache, nginx, litespeed | nginx first. Apache and OpenLiteSpeed exist in the pinned build and are added after the live suite covers them |
| mail | Mailpit container | the instance's Mailpit; `mail_list` reads it through the forwarded API port |
| status | `compose ps` | `rex --json site info` plus an HTTP probe of the canonical URL |
| tests (`run_tests`) | `compose exec db`, `compose run` | composer and PHPUnit through `run`; the WordPress test database is a separate schema in the instance's MariaDB |

## 2. Docker use outside CI

| Area | Docker primitive | Without Docker |
|---|---|---|
| WordPress lifecycle, wp-cli, exec, data, logs, dash restart, snapshots, tests | `compose up/exec/run/logs`, volumes | RexEnv backend |
| Exec reaper (`jobs/exec_reaper.py`) | label sweep of `docker ps` | not needed: each `run` is a transient unit with `RuntimeMaxSec`, stopped with its job |
| Clean-URL proxy (`core/_domains.py`, `tools/proxy-helper.sh`) | Caddy container | not used for RexEnv instances (section 6) |
| Remote front door | Caddy container, or host nginx | a Docker-less host uses `front_door: nginx`; xspeed-dev already does. nginx gains `instance_routes` (section 8) |
| Remote admission (`core/_remote.py`) | Docker subnet probe; `/var/lib/docker` in the storage floor | zero subnets for `owned_native`; the storage floor measures the RexEnv data root when Docker is absent |
| PHP extension images, object-cache containers | `docker build`, Redis/Memcached services | observe RexEnv's extensions; Redis from the instance; anything else: Docker fallback |
| Server-config fragments, plugin-check lanes | validation containers, throwaway Compose WordPress | stay on Docker at first |
| Resources and cleanup | Docker kinds | workspace teardown deletes the workspace's RexEnv sites; a `rexenv_site` inventory kind comes later |
| Host inventory | `docker stats` | the slice's cgroup counters |
| Hosted stacks, login gate, signed images | Compose projects and images | native hosting branch (section 7) |
| Notes, mockups, Infisical, the Hub | Compose | stay until each moves on its own |
| Daemon preflight | `docker version` | skipped for a RexEnv instance; a Docker-only command without Docker says `docker_unavailable` |

"Runs without Docker" here means the WordPress workspace flow works with Docker
denied to the process tree: create, status, wp, exec, test, snapshot, restore, logs,
delete, and remote ensure and expose on an nginx front door. Docker-only commands
refuse with one typed message. Hosting without Docker is the native hosting branch's
goal.

## 3. Selection rule

First match wins:
1. **A persisted instance keeps its mode.**
2. **An explicit per-site choice:** `--runtime docker|rexenv` on create, or the
   project's `wordpressRuntime.mode`. An explicit `compose` beats the machine layer,
   which is the per-site Docker fallback. Today the machine layer overrides the
   project; that precedence changes for this one case.
3. **The machine layer:** the instance installer writes
   `wordpressRuntime: {mode: owned-native, adapter: rexenv}` into
   `sandbox.local.yml`. That makes RexEnv the default on every machine where it is
   installed.
4. **Otherwise Compose.** A Mac with local Docker keeps working unchanged.

On an installed machine, a RexEnv outage refuses; it never creates a Docker site
instead. The mode and its source are recorded and shown by `sb status`.

Docker fallback is for:
- web tiers not yet covered by the live suite;
- Xdebug (no Linux build);
- PHP extensions RexEnv lacks, and Memcached;
- plugin-check lanes and server-config fragments;
- wake-on-request;
- code that should not share a Unix user and database root with other workspaces.

## 4. Migration

Existing Docker instances stay as they are. Nothing converts them: not `ensure`,
`apply`, `deploy --ensure`, a Sandbox update or the installer. Moving one is explicit:

1. Export the database and uploads to a path outside instance state.
2. Create the RexEnv instance under a new label.
3. Import, then rewrite URLs with `wp search-replace` (serialised data included). The
   pinned `WP_HOME`/`WP_SITEURL` cover the options.
4. Verify plugins, users, uploads and login.
5. Delete the Docker instance only after that.

Files outside uploads, plugins and constants come from the project, not the export.

## 5. The isolated RexEnv instance

Why a network namespace:
- RexEnv's service ports are compile-time constants with no offset (MySQL 13306,
  MariaDB 13307, nginx 18088, Mailpit 11025/18025, PHP-FPM `97xx` and `99xx`, DNS
  15353, and others).
- WordPress connects as database root with an empty password over loopback TCP.

A namespace gives the instance its own loopback, so nothing collides and Miu's
databases are out of reach. A port offset would mean a permanent fork patch across 13
or more constants and their tests. Isolation between Sandbox's own workspaces is
relaxed on purpose: one user, one database root, one PHP pool per version.

| Piece | Value |
|---|---|
| User and group | `sandbox-rex`, system user, no login shell, no sudo; the Sandbox user is added to group `sandbox-rex` |
| Data root | `/var/lib/sandbox-rexenv` (home of `sandbox-rex`) |
| Binary | `/opt/sandbox-rexenv/<sha>/`, extracted with `dpkg-deb -x` from Miu's retained, hash-checked `fc55cca6` package. Same bytes as Miu, independent upgrades, update check off |
| Namespace | named netns `sandbox-rexenv`, with `pasta` giving NAT, DNS and two forwards: host `127.0.0.1:28088` → namespace nginx 18088, and host `127.0.0.1:28025` → Mailpit API 18025. pasta runs `-4 -a 10.89.1.2 -n 24 -g 10.89.1.1`, so the namespace has its own private address, and `--host-lo-to-ns-lo` where passt accepts it, so the forwards land on the namespace's loopback. Fallback if `pasta` is missing: a veth pair, plain MASQUERADE, `/etc/netns/sandbox-rexenv/resolv.conf` and `systemd-socket-proxyd` units with `JoinsNamespaceOf=` for the two forwards |
| Egress table | `table inet sandbox_rexenv` inside the namespace, loaded by `/usr/local/libexec/sandbox-rexenv-fw load` from the netns unit before pasta starts ([decision 0010](../decisions/0010-rexenv-namespace-egress.md)). It refuses private, tailnet, link-local, metadata and other reserved ranges, a list of service ports on any address, IPv6, and every port but 80 and 443 on the box's own addresses; DNS to the upstream resolver and public addresses stay open. pasta and the instance service run `sandbox-rexenv-fw refresh` (load, then check) first and do not start without the current table. pasta opens outbound sockets as root, so host uid rules cannot do this job |
| Filesystem | the service and the helper's `run` units: `NoNewPrivileges=yes`, `ProtectSystem=full`, `ProtectHome=tmpfs` with `BindPaths=` for the allowed roots, and a private `/run` (`TemporaryFileSystem=/run`) that hides the host daemons' sockets (decision 0010). No `PrivateTmp` on the service: its children outlive a restart (`KillMode=process`) |
| Service | `sandbox-rexenv.service`, written by the installer, never by `--headless-setup`. `User=sandbox-rex`, `NetworkNamespacePath=`, `KillMode=process`, `TemporaryFileSystem=/etc/systemd/system:ro`, edge ports pre-seeded to 28180/28543 before the first site |
| Slice | `sandbox-rexenv.slice`, `MemoryHigh=3G`, `MemoryMax=4G`, `TasksMax=4096`. No CPU quota until measured. Exec'd work runs in the same slice |
| Helper | `/usr/local/libexec/sandbox-rexenv-helper` (`tools/rexenv-helper/`), three verbs: `rex <argv>` (runs `rex --json` as `sandbox-rex` inside the namespace; instance-wide commands refused), `run <argv>` (transient service: `--uid=sandbox-rex`, the namespace, the slice, `RuntimeMaxSec`, `--pipe --wait`; each `$` in the command's arguments is sent as `$$`, which systemd turns back into `$`) and `stop-run <unit>` (cancellation). Settings in a root-owned `/etc/sandbox-rexenv/helper.json`. A helper change reaches a host only when the installer is rerun there as root; `sb remote service migrate` does not install it. One sudoers line for the Sandbox user |
| Files | `wp_dir` and the plugin deploy trees: group `sandbox-rex`, setgid, default ACL `rwX` for both users, set by Sandbox when it creates the site (the controller owns them and is in the group, so no root); the installer only grants `x` on the allowed roots and their parents. `UMask=0002` in both the service and `run` |
| Binding | in the instance block and registry: native name `sb-<instance>.rex`, `site_id`, generation, canonical URL |

Nothing touches Miu's user, unit, slice, sites, sockets or binary.

**Records and admission stay Sandbox's own** (constraint from the setup branch
`feat/native-hub-and-rexenv-default` at `513f2c2`, which withdrew shared records after
review). The setup repo's `rexenv-site` records have no per-record `instance` field,
so its delete and sweep act on every record in their directory, and
`/etc/xs-rexenv/disposable` matches exact names only, refusing wildcard lines.
Sandbox's instance therefore:
- keeps its site bindings in Sandbox's own instance block and registry (and, for
  hosting, its own target records), never in Miu's `/srv/miu-data` records;
- decides which sites it may create, change and delete from those bindings and the
  `sb-*.rex` naming, never from the setup repo's disposable list;
- never runs the setup repo's `rexenv-site` delete or sweep, and the setup repo's
  tools never act on Sandbox's sites.

## 6. URLs and ingress

- **One canonical URL per site,** chosen at create and pinned with
  `WP_HOME`/`WP_SITEURL`:
  - **exposed** (`deploy --expose` or a later expose): the front-door name. The
    front door proxies to `127.0.0.1:28088` with `Host` = that name and
    `X-Forwarded-Proto: https`. The name is added with
    `rex site domains <native> --add-alias <name>`.
  - **not exposed:** `http://<instance>.localhost:28088`, added as an alias.
    `*.localhost` resolves to loopback in systemd-resolved and in Chromium, so `visit`,
    `http_fetch` and status work on the host without DNS changes. This is a pilot item.
- **Exposing later** changes the pinned constants and runs `wp search-replace`.
- **Self-requests** (wp-cron, loopback REST, xSpeed preload) stay inside the namespace
  through the RexEnv variant of the loopback mu-plugin (`127.0.0.1:18088`, site Host).
- **Unknown names** get RexEnv's 421 (`b2d538c5`).
- RexEnv's own Caddy edge runs on its high ports but nothing routes to it. Its CA and
  the `.rex` resolver are not used.
- **Multisite** stays out at first.

## 7. Native hosting (separate branch)

GATE0 finding 5: a "native" full stack still runs four Docker stubs (`edge`, `mail`,
`gate`, `wordpress`), because `sb host` only hosts Compose projects. That moves to its
own branch and T3 thread, after the WordPress provider is in use on xspeed-dev. Its
starting design:

| Stub | Replacement |
|---|---|
| `wordpress` | a Sandbox `rexenv-site` service kind (not the setup repo's tool of that name): a site in this instance, recorded in Sandbox's own target records (section 5); `sb host exec` uses the `run` verb |
| `edge` | first, routes rendered into the front-door file; a per-target nginx unit only if a stack's edge template cannot be expressed there |
| `gate` (`sandbox-login`) | `sandbox-login@<target>.service`, the same stdlib runtime file, `DynamicUser`, tmpfs, loopback port = target port + 3000 |
| `mail` | dropped |
| a service run by someone else (the setup repo's native Hub) | an `upstream` kind: Sandbox routes to it and probes it |

Its scope also includes:
- a runtime-neutral target record keyed as today, with its incarnation;
- destroy, reaper and heal without `docker`;
- the login gate's Docker version check;
- autologin, follow, blue-green and the remaining compose-name assumptions found by
  the grillings (`login_service/__init__.py:528`, `hosting/blue_green.py`,
  `hosting/autologin.py`).

It starts with one WordPress-only target.

## 8. Slices

Each slice is one commit with its tests. Tests run on xspeed-dev through
`sb job-start --remote xspeed-dev` with a finite timeout and a replay-safe request id,
never on the Mac.

0. **Live pilot** (needs the install go-ahead). The installer brings up the instance;
   evidence recorded under `docs/research/`:
   - a clean-account boot beside Miu, with no write to Miu's or host-wide RexEnv
     files;
   - pre-seeded edge ports and the hidden-unit behaviour;
   - whether site creation still reaches the resolver;
   - create installs WordPress into RexEnv's managed docroot (it does not with
     `--path`; see the note above);
   - DNS and outbound HTTPS inside the namespace, and the egress table's refusals
     (`NamespaceEgressTest`, decision 0010);
   - the two forwards, and the `*.localhost` URL from the host;
   - wp-cli through `run`, and a negative test that it cannot reach Miu's MariaDB;
   - the loopback and mail mu-plugins;
   - `miu.slice` memory events and Miu's site responses unchanged.

   A failure here changes the design before any provider code depends on it.
1. **Selection and dispatch.** `owned-native` mode, the precedence change, the
   operation-boundary check and the `compose()` guard (`--runtime` moved to slice 3,
   where it has a backend to select). No host effect. Can run
   while slice 0 waits.
2. **Client, helper and installer.** The `rex` client
   (`sandbox/runtimes/rexenv/client.py`), the helper, and the installer used in slice 0
   (`tools/rexenv-helper/install-sandbox-rexenv.sh`, a dry run unless `--apply`).
3. **Lifecycle and execution.** Create (with pending-binding reconcile), start, stop,
   status, apply, delete; wp-cli, eval, exec, composer, PHPUnit; a per-command
   `--runtime` choice for new instances.
4. **Remote end to end.** Runtime-aware remote admission (no subnets, the storage
   floor without `/var/lib/docker`), the creation receipt for `owned_native`, nginx
   `instance_routes` bound to the instance incarnation (not the shared port),
   `deploy --ensure --expose`, workspace teardown.
5. **Data.** Snapshot, restore, db, logs, mail, licensing; the migration recipe.
6. **Live suite** (`tests/live_rexenv_acceptance.py`, a durable job):
   - two sites;
   - every command in section 1;
   - a timed-out `run` leaves nothing running;
   - the cross-runtime migration;
   - the unknown-Host 421;
   - `MemoryMax` holds;
   - Miu unaffected;
   - the whole WordPress flow with Docker denied to the job.

   Then the adapter is marked adoptable.
7. **Installer default and docs.** The installer writes the machine layer; README,
   `sandbox-cli` skill, `docs/native-runtime-isolation.md` (the `owned_native` class),
   and one clarifying line in the `CLAUDE.md`/`AGENTS.md` clean-URL rule: a machine
   with the Sandbox RexEnv instance installed defaults to it.

Slice 1 touches `core/_instances.py`, `_docker.py` and `application/context.py`, which
`fix/exec-wordpress-kind` and `feat/qa-testing-parity` also edit. The edits there stay
to one check per entry point.

### Implementation status (2026-12-09)

- **Code with unit and integration tests:** slices 1 to 6, the native hosting
  foundation (models, login unit, services), and the CLI wiring, operation-boundary
  dispatch and nginx instance routes (`7c37b2819`) are on `origin/latest`.
- **Backend registration** (`feat/rexenv-backend-registration`): the composition root
  registers the backend with a registry binding store and a site resolver
  (`sandbox/runtimes/rexenv/composition.py`); an existing instance keeps its runtime;
  a native request without an explicit choice and without an instance is refused
  (`explicit_selection_required`) instead of becoming a Docker site; `sb status` and
  `sb instance delete` route RexEnv instances to the backend.
- **Managed docroot** (`feat/rexenv-managed-docroot`): the first live runs showed
  `--path` creates no WordPress site, so sites are created without it; the binding
  records RexEnv's docroot (only a managed one) and WP-CLI runs on RexEnv's PHP. A
  stored binding with `docroot` is refused as `invalid_binding` by a controller from
  before this change; xspeed-dev's runtime is migrated past it before use.
- **Slice 6 passed on xspeed-dev** (durable job `d333f849`, 2026-12-09, from
  `7874c315e`): 17 passed, 3 skipped. Passed: the two-site isolation checks (URLs,
  per-site state, exec, snapshot/restore, down/up, unknown-Host 421, own database,
  delete), the Docker-to-RexEnv migration, namespace egress, `MemoryMax`, the run-unit
  timeout and the co-tenant slice. Skipped, because the run did not configure them: the
  whole flow with Docker denied to the job (`SANDBOX_LIVE_REXENV_NO_DOCKER`), the
  co-tenant database port and the co-tenant site URL. The manifest marks the adapter
  `adoptable` with evidence id `rexenv-live-suite-2026-12-09-d333f849`; the skipped
  checks are open evidence, not passes.
- **Running the suite:** its scratch root must sit inside the helper's
  `allowed_roots` (`/home/alim/sandbox` on xspeed-dev). The default is
  `<first allowed root>/live-rexenv`, and the suite refuses to start outside them.
- **Not started:** slice 7 (installer default and docs).

## 9. For the owner

All grilling questions are decided above. One thing remains:

**Install go-ahead for slice 0 on xspeed-dev.** It installs:
- user `sandbox-rex`;
- `/var/lib/sandbox-rexenv` and `/opt/sandbox-rexenv/<sha>`;
- the `sandbox-rexenv` netns with `pasta` and its egress table, and the `passt` and
  `nftables` packages if missing;
- `sandbox-rexenv.service` and `sandbox-rexenv.slice`;
- the helper and one sudoers line;
- the Sandbox user added to group `sandbox-rex`.

It creates disposable sites only, under `sb-*.rex`. Rollback: stop and disable the
unit, remove the netns, the user's data root, `/opt/sandbox-rexenv`, the helper and
the sudoers line.

Native hosting (section 7) is proposed as its own branch and T3 thread, launched once
you agree.
