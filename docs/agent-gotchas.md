# Agent gotchas

Numbered traps and invariants, moved out of `CLAUDE.md`. Read only the section
you need: `CLAUDE.md` names the number for each area. Numbers are stable, because
code comments and specs cite them ("CLAUDE.md gotcha 35" means section 35 here).
A change that alters one of these behaviours updates its section in the same commit.

## 1. WP_ENVIRONMENT_TYPE

`WP_ENVIRONMENT_TYPE` must be `local` — `development` silently 401s Application Password REST calls.

## 2. Plugin symlink depth

Plugin symlinks at depth 1 only (`runtime/wp/wp-content/plugins/<slug>`); `get_plugins()` ignores subfolders.

## 3. Bind-mount path

Bind-mount at the same absolute host path (`${SANDBOX_PLUGINS_HOST}:${SANDBOX_PLUGINS_HOST}` — don't simplify).

## 4. MCP restart

MCP tool changes need a Claude Code restart.

## 5. Nested git repos

`git rm -rf --cached` for nested git repos (not `git rm --cached`).

## 6. Post meta JSON

`wp post meta update` JSON needs shell: `docker compose run --rm --entrypoint sh wpcli -c '…'`.

## 7. Xdebug trigger

Xdebug is trigger-gated (`XDEBUG_TRIGGER` required); background traffic skips the debugger.

## 8. Pretty permalinks

Pretty permalinks need `AllowOverride All` — compose `command:` override on `wp` service patches Apache default and enables `headers expires deflate brotli setenvif` for plugin `.htaccess` rules.

## 9. Snapshots are local

Snapshots are local-only; shareable fixtures → WXR seeds or wp-cli scripts.

## 10. wp-config constants

wp-config constants go in `WORDPRESS_CONFIG_EXTRA` (compose env). `wp config set` values persist across restarts and `sb apply` (the entrypoint only creates a missing wp-config.php) but are lost on recreate or fresh install.

## 11. Mail capture

Mail capture via `00-sandbox-mail.php` mu-plugin (auto-written on `sb up`).

## 12. Restore resets the DB

`restore` runs `wp db reset --yes` first — tables created after snapshot are dropped.

## 13. Subdomain multisite

Subdomain multisite needs `*.<name>.tst` wildcard Caddy block + SAN (not `*.tst`).

## 14. Herd PHP version

On Herd: `phpVersion` → `php<MM>` binary; `herd isolate` after `herd secure`.

## 15. Download cache

Downloads cached in `runtime/dl-cache/`; 12h revalidation. `./sb cache [info|clear]`. Not on Herd.

## 16. Carried-over tokens

`bridge_token`, `app_password`, `autologin_token` carried over by `_build_instance_block` — don't drop them.

## 17. WP Abilities order

WP Abilities: categories register on `wp_abilities_api_categories_init` (before `wp_abilities_api_init`).

## 18. wp-cli routing

wp-cli via `docker compose exec` on web; falls back to `compose run --rm wpcli` when web is down.

## 19. Proxy mounts the directory

Proxy mounts the DIRECTORY (`runtime/proxy:/etc/caddy:ro`), never the Caddyfile itself — a file bind mount pins an inode and `regen_caddyfile()` replaces the file, so the container loses `/etc/caddy/Caddyfile` and every `caddy reload` fails. `sb doctor` asserts config domain == Caddyfile route == readable-in-container.

## 20. Baked-path artifacts

Baked-path artifacts (compose, herd shims, Caddyfile, venv) REGENERATE on relocate; data moves cleanly.

## 21. Killing sudo children

An unprivileged process cannot kill a `sudo -n <cmd>` child: killing `sudo` leaves the root worker holding the stdout pipe, so `communicate()` blocks past the budget. Bound elevated commands with `timeout -k 1 N` INSIDE sudo, and start every child with `start_new_session=True` so the group can be killed.

## 22. Host storage attribution

Host attribution: `sb resources status --remote R` starts with one line per group (Docker images, build cache, volumes, workspaces, stacks, Miu, the rest) from the saved scan, with its age and an `unexplained` rest. `--fast` (cached index, seconds) / `--refresh` (rebuild it). The daily cleanup and the panel's Full rescan rebuild it in the `sandbox-storage-index` user unit (`sandbox/resources/index_refresh.py`); a truncated walk never replaces a complete index. `docker system df` does NOT cover `/var/lib/containerd`.

## 23. Reclaiming host storage

Reclaiming host storage: `sb resources status/plan/cleanup --tier safe|tmp|all` (classes PROTECTED/LIVE/STOPPED/REGONLY/BASE/ORPHAN) + `sb workspace release|ttl|reap` (release and ttl take the deploy-src checkout name, never a job label). NEVER `docker volume prune`: live site data reads as dangling. As standalone candidates, only `sandbox-<workspace>_*node-modules` volumes are eligible; complete workspace/authorized CI teardown also removes exclusively owned project volumes (gotcha 31). A workspace's unlabeled stray container is removed only when the plan named it (`remove_containers`, spec 080) and its fresh inspect still matches the planned fingerprint; `assess_stray_container` in `sandbox/resources/workspace_teardown.py` is the one ownership rule, shipped into the probe. Deletions are manifested at `$SANDBOX_HOME/runtime/resources/deletions/<run>.jsonl` BEFORE they happen. Default TTL 7 days. Remote resource commands go through the authenticated control-plane service and run the probe code installed on the host, so a resource fix takes effect remotely only after `sb remote service migrate <remote> --confirm` (check `runtime_revision_state: match`). The storage monitor is bounded and cache-only; `--scheduled` is a trigger label, not authority. `--dry-run` never deletes, but may write the local monitor record and a dry review plan. Automatic cleanup and real reaping are off by default. `sb resources schedule` renders a disabled local systemd unit or review-only launchd plan; launchd activation refuses because it cannot enforce the configured timeout. Systemd activation or receipt-bound removal requires `--confirm` and never installs on the monitored remote. `sb resources routine --remote R --enable|--disable --confirm` / `--status` is the remote-side timer (spec 057): it reaps the safe tier on the host with trigger `scheduled_routine`, skips while `runtime/resources/reclaim-host.lock` or a hosting apply lock is held, keeps 30 run records, and needs systemd lingering plus a migrated runtime.

## 24. WordPress and PHP version pins

`wpVersion` is an EXACT build, never a line: `"7.0"` installs 7.0.0 and stays there while 7.0.4 ships. Leave it unset (tracks the current release) unless the task needs one specific build; a reported version in a bug report is not by itself a reason to pin. `phpVersion` pin freely. `sb apply --project-dir` reconciles core in place (pin = that exact build in either direction, no pin = current release, then `wp core update-db`) — nothing else re-versions a running instance, because core lives in the bind mount.

## 25. Pro plugins on a remote

Pro plugins on a remote: `sb remote plugins <name>` (auto on `sb deploy`, `--no-pro-plugins` opts out) mirrors `defaults.pro_plugins_home` (default `~/Sites/plugins-pro`) to `<remote $SANDBOX_HOME>/plugins-pro` with `rsync --delete` and registers those slugs as bare paths in the REMOTE user-global catalog, so every instance there lists them under Plugins -> Sandbox On-Demand (never auto-activated). Fingerprint receipt in `$SANDBOX_HOME/runtime/pro-plugins/<remote>.json` makes an unchanged push a no-op; host-configured entries are left alone; keys still come from `sb license`.

## 26. Instance aliases

Instance `aliases` (extra hostnames, `sandbox.config.json`): one declaration drives four things — a Caddy site block per alias on the same port, the alias as an extra SAN on the instance's ONE cert (keyed by its primary domain, so the alias block reads the primary's cert files), host-aware `WP_HOME`/`WP_SITEURL` in `WORDPRESS_CONFIG_EXTRA`, and the persisted instance block. The wp-config part matches `HTTP_HOST` against the declared list ONLY: an unrecognized host (spoofed `Host`, the primary domain, wp-cli) leaves both constants undefined and WP falls back to the `home`/`siteurl` options — that allowlist is the security control, do not widen it. Empty for multisite (`wp_site.domain` already maps hosts to sites) and herd. Resolution is the operator's: only `.tst` is wildcarded locally. Remote: `sb deploy --expose --alias <host>` (repeatable, defaults to the project declaration); routes are per-hostname files so a changed `--domain` leaves the old one serving — reported as `stale_routes`, deleted only with `--prune-routes`.

## 27. Remote front door

Remote front door (`front_door` in the remote registration, set once with `sb remote add --front-door caddy|nginx`; unrecorded = `caddy`). `nginx` is for servers whose incumbent nginx (xCloud and other panels) already owns 80/443: Sandbox writes ONLY `/etc/nginx/conf.d/sandbox-<name>.conf` (root 0600, `$host` guard returning 444, never `default_server`, never `nginx.conf`) under the flock `/run/lock/sandbox-edge-nginx.lock`, with `nginx -t` + reload + route-marker curl and auto-restore. Basic Auth is a `map` inside that 0600 file, not an htpasswd that panel-user workers could read. It serves `sb host` routes and the MCP control route only; `deploy --expose`, aliases and `preview` refuse with `front_door_capability_unavailable`. Inspect or remove routes with `sb remote edge <remote> [--remove-route <name> --confirm]`. Caller code checks `front_door.require_capability()` before side effects; never branch on the mode string elsewhere.

## 28. Remote runtime compatibility

Remote runtime compatibility (spec 061): consumers accept the installed runtime when its declared control protocol (`SANDBOX_REMOTE_MCP_CONTROL_PROTOCOL` in the unit, reported as `compatibility` by `sb remote service status`) serves this checkout, so different revisions can share a remote; a unit without the declaration is `exact_only`. A fix to remote code still needs `migrate` (check `runtime_revision_state: match` for that). The revision hashes every shipped path in `HASHED` (`sandbox/services/runtime_revision.py`); a new top-level path must be added there or to `NOT_HASHED`, or prepare refuses it. `--strict-runtime` / `SANDBOX_STRICT_RUNTIME=1` demands the exact revision and holds a pin under `<remote SANDBOX_HOME>/runtime/remote-pins/`; a confirmed migrate refuses over unexpired pins unless each is named with `--break-pin HOLDER` (`sb remote pin list|release`). Pin protection lives in the shared installer (`migrate_remote_mcp_service` runs its one install command under `pins.INSTALL_GATE`, which holds the remote `remote-pins/.lock` flock until the install exits), so `remote up` and provision refuse over binding pins too and installs never overlap; never add an install path around it. Bump `CONTROL_PROTOCOL_SPOKEN` (and `_OLDEST_SERVED` when dropping support) in `sandbox/remote_runtime/protocol.py` whenever a controller-to-runtime payload or receipt shape changes. The registration lock is per remote; never take it unnamed when you know the remote. Changing a transport's payload keys needs a `CONTROL_PROTOCOL_SPOKEN` bump, then `python -m sandbox.remote_runtime.shapes --write`; the shape test fails otherwise. The writer also records `verbs.job.exec.since`, the protocol at which the job payloads or remote-job CLI flags last changed: readiness and the workspace preflight accept a runtime at or above it even when the controller speaks a newer protocol, so a job argv flag change needs a bump too (decision 0014). `verbs.server.cli.since` does the same for `host exec` and the listed `host` commands on a joined remote (decision 0030), and `verbs.server.cli.grammar` lists the `host` arguments that minimum accepts: a command with a newer flag is not admitted below the current protocol, and only `shapes --write` changes the list; any other caller of `authenticated_target_identity` passes no verb and keeps the global rule. Build a mismatch refusal with `sandbox/resources/runtime_mismatch.py`, so it names the older side, both revisions and one command.

## 29. Development ranges

Development ranges (spec 063) are allocated in the runtime, not at admission: `compose()` in `sandbox/core/_docker.py` (and the generic Compose adapter's `ensure`/`apply`/`destroy`) allocates before `up`, passes `runtime/network-ranges/overrides/<instance>.yml` last, and frees on a volume-removing `down`; every reap sweeps instances no longer in the registry (`_sweep_ranges` in `reconcile_after_removal`), removing their networks before releasing them and retrying any it had to keep. A Compose call built outside `compose()` (detached jobs, piped stdin, MCP) must run inside `with range_compose_session(instance, args) as (range_args, fds)`, passing `range_args` after its `-f`; a detached launch also passes `fds` as `pass_fds` so the child keeps the range lock until it exits. All of it is inert unless `$SANDBOX_HOME/runtime/network-ranges/state.json` exists. A new teardown path that removes a stack without `compose down -v` or reap must unregister the instance (the next reap frees it) or call `remote_network.runtime.release_removed_instances`, or the subnets stay counted.

## 30. Remote readiness

Remote readiness (spec 063 US2): every remote submission gates on `sandbox.readiness.gate.require_ready` before any transfer — a new submitting `RemoteJobTransport(...)` must pass `readiness=require_ready` (the transport hands the gate its submission, so the caller's resolution is reused) (control-only calls such as status or retry do not), and a direct `deploy_exact_working_tree` caller must call the gate first; `tests/test_readiness_gate.py` checks both by AST. A path that rewrites a remote's `mcp_service` record or assigns a range must call `_invalidate_readiness(name, before=True)` (`sandbox/commands/remote.py`) before its first remote write, which refuses when proofs cannot be withdrawn, and `_invalidate_readiness(name)` after the record changes (it rotates the generation token that fences in-flight checks). A submission handler's `except TargetResolutionError` calls `sandbox.readiness.errors.raise_registration_refusal(exc)` (or returns `registration_refusal(exc).to_payload()` in MCP) before its generic exit. `RemoteNotReadyError` (`sandbox/readiness/errors.py`) subclasses `RemoteJobAdmissionError`, so catch admission refusals rather than generic exceptions; keep readiness key reads out of the protocol-fingerprinted modules listed in `sandbox/remote_runtime/shapes.py`.

## 31. Remote storage floor

Remote storage floor (spec 066): `storage_floor_gb` on a remote registration (`sb remote set-storage-floor R --gb N`, 0 clears) makes `deploy_exact_working_tree` run `sandbox.resources.storage_floor` after the network-capacity admission and before any remote write: free space (min of deploy-src and `/var/lib/docker`) minus live reservations minus a per-repo estimate must stay >= the floor, else `StorageFloorAdmissionError` -> `RemoteJobStorageFloorError` (`remote_storage_floor`). With a floor, an unmeasurable probe refuses. Reservations live 45 minutes in `<remote SANDBOX_HOME>/runtime/storage/reservations.json` under a flock. The helpers in `sandbox/resources/workspace_teardown.py` are injected verbatim into the remote resource program: stdlib only, imports inside the function body. A worktree reclaim tears down the whole `sandbox-<workspace>` project (never `sandbox-host-*`) before deleting the checkout. Authorized CI cleanup holds the same reclaim guard through stack teardown and broker source removal; failures keep source and retained cleanup state. `sb host heal` only `docker start`s exited hosted containers whose on-failure retries ran out, and only above the floor.

## 32. Infisical

Infisical capabilities: spec 067 sources stay read-only, one Viewer identity per project, distinct controller OS-store credentials, one login and one exact read. Spec 069 ownership uses separate o1-digested read/create grants over the full canonical map and project root; one login per bounded worker session, exact-item create-only operations, durable attempted-before-GO, and unexpired foreground-human approval. Cleanup is a separate human operation with a fresh read grant. Both paths forbid list/search/export/admin, ambient proxy/credential discovery, redirects, public fallback, token persistence, keyring discovery and Linux unlock/daemon startup. Tailscale is reachability only; verified HTTPS and explicit identities provide authority. Native bootstrap and Cloudflare cleanup remain operator-managed. The ownership write authority and this rule amendment require human security review before release. Existing file-source behavior stays unchanged.

Decision 0034 adds secret stores, the only way to save a NEW secret in Infisical: the owner registers exact places in `$SANDBOX_HOME/secret-stores.json` (mode 600, never in `sandbox.config.json`, which an older Sandbox on the same machine would refuse) and signs each device in once with `sb secrets store login`. A login is bound to the place and the rules, not to key names. Create is the default, replace needs `--replace-only` and the registration, and there is still no list, delete, export or reveal. A saving login has the Member role in its whole Infisical project, so folders and "create only" are limits of Sandbox only: separate groups need separate projects, and a production project gets no saving login. While a store takes new keys, a new key in the `personal` file is refused (`store_preferred`; `--local-only` on purpose). Never fall back to a file when the server is unreachable. The same human security review applies before release.

## 33. Wildcard subdomain hosting

Wildcard subdomain hosting (spec 070 Stage 2): hosted targets under an enabled zone on an nginx remote use shared wildcard coverage without writing an individual Cloudflare DNS record. Targets bind as dependents in the remote's zone coverage store (`pending` before apply, `bound` after delivery). `cloudflare.dns: auto | exact` controls target DNS mode (default: `auto`). Apex domains, multi-level subdomains with no parent zone, multi-route targets, and image activation require `exact`. On `sb host destroy`, target routes and web services are dropped and the store dependent released, while the shared `*.zone` record and fallback catch-all configuration file are retained. `--allow-record-overwrite` permits `managed_record_drift`, never `record_not_owned`.

## 34. Controller auto-update

Controller auto-update (spec 072, `docs/controller-auto-update.md`): `sandbox.controller_update.hook.maybe_auto_update` runs right after `parse_args` in `sandbox/cli.py`, before any effect; keep it there, and keep anything that writes to stdout or stderr after it. It may fast-forward the checkout to a recorded remote revision only after `git fetch` from the checkout's own GitHub `origin` proves the revision is on `origin/<upstream>`; never take code from a remote server. It is silent for `--json`, `SANDBOX_DURABLE_JOB_ID`, `SANDBOX_AUTO_UPDATE_REEXEC` and `SANDBOX_AUTO_UPDATE=0`. Hints live in `$SANDBOX_HOME/runtime/controller-update/state.json`, written by `migrate_remote_mcp_service` after a confirmed install and by `remote_mcp_service_status` from the remote receipt `$HOME/sandbox/runtime/source-revision.json`; both go through `_record_controller_hint` with `_remote.RUNTIME_DIR`, so tests that relocate it stay off the real state. `python -m sandbox.controller_update.refresh` is a cross-revision contract: an old controller runs it in the new checkout, so later revisions must keep it.

## 35. Stack and target lifetimes

Stack and target lifetimes (spec 077, `docs/remote-hosting.md`): the remote record `$SANDBOX_HOME/runtime/target-lifetimes/<compose_project>.json` is the authority, read and written only through `sandbox/hosting/lifetime/hoststore.py`, which is shipped verbatim over SSH (`python3 -c`), so keep it stdlib-only, Python 3.8 syntax, no package imports, and put every claim, validation and eligibility rule there once. A missing, unreadable or invalid record is protected; never treat its absence as a delete signal. The reaper (`sandbox/hosting/lifetime/reaper.py`) runs on the host (routine first pass, `stack reap --here`), re-checks eligibility under the store lock, writes manifest intents before removing anything, and reuses `host destroy`'s command builders; a change to it reaches a remote only after `sb remote service migrate`.

## 36. Share links

Share links (spec 081, `docs/login-service.md#sharing-a-private-site-share-links`): a link is `https://<gate>/s/#<128-bit token>` (Story 7), and only the token's SHA-256 is stored, on the gate's tmpfs; the public id is `l-` + its first 12 hex, and every bad `POST /s/` gets one 404 after the same scan of all records. Old `/s/l-<32 hex>` links open until they expire (marked `LEGACY(081 short links)`, removal is tasks.md T049). The gate hostname is not a secret. `sb host share create --json` returns the link only when the manifest sets `share.agent_mint: true`; otherwise the 075 terminal-only rule holds, and MCP refuses. Never put a link in a log, audit line, state file, argv or job output: records go over SSH stdin, and `create` refuses inside a durable job. The gate runtime (`login_service/runtime.py`) repeats `share.unsafe_path`/`scope_covers` because it is injected as one stdlib file; keep both copies identical (`tests/test_share_gate_runtime.py` compares them). Gate hostnames reach `sandbox-login` on its own loopback port, the target's port plus 3000; `share.private` makes both front doors answer every other hostname with 404. Every hosted response carries `X-Robots-Tag: noindex, nofollow, noarchive` unless `indexing: public`; `tests/test_hosted_noindex.py` fails if a renderer branch drops it. `X-Sandbox-Share-Session` is the gate's alone: `_site_headers` drops every visitor copy, and with `share.vouch_secret` the gate adds one HMAC-signed copy per session forward (contract in `docs/login-service.md#vouching-for-share-visitors`); never forward it from anywhere else.

## 37. Agent Notes

Agent Notes (`sb notes`, `sb mockups`, `docs/agent-notes.md`): the bearer token lives in a secrets-broker source (default `personal:SANDBOX_NOTES_TOKEN_<REMOTE>`) and is used only inside the `sandbox-notes-mcp` use-profile child (`sandbox/notes/child.py`, stdlib only, run with `-I`); never read it into the parent, put it in argv, or print it. `sb notes login` mints it over the service's tailnet trust; the owner runs it once per machine. `login` and share-link creation refuse inside a durable job.

## 38. Published ports

Published ports are loopback-only: `_port_lines` in `sandbox/core/_docker.py` binds every instance port to `127.0.0.1` (plus the Docker bridge gateway on Linux, for `host.docker.internal`). Render new ports through it, never as a bare `"<host>:<container>"` string. `exposeToNetwork: true` is the only way to publish on every interface; it is resolved in `resolve_expose_to_network` (`sandbox/config/wordpress.py`) from the project's own layers only, never from user-global config or a `deploy-src` copy. `sb status` compares it with the running containers' publishers.

## 39. Collecting job artifacts

Read `docs/decisions/0028-job-artifact-collection-lock.md` before you change how a job ends or how its declared files are copied. A reconciler that ends a job does it inside `with ending(...)`, and leaves the job, its leases and its workspace alone when that yields False.

## 40. Failed host applies

Read `docs/decisions/0029-close-apply-refused-before-effects.md` before you add a step to `_apply_host_unleased` or change how a failed apply closes its delivery. Between `attempt.reserve` and the first `attempt.checkpoint` a step may only read; a write there needs a checkpoint first, or the next apply is admitted over an unproven effect.

## Clean URLs

**Clean URLs default to Docker/Caddy.** The Sandbox Caddy proxy plus Sandbox-owned DNS is
the DEFAULT provider on every platform and runtime; host-incumbent ingress, scoped resolver
adoption, and native runtimes are opt-in (`./sb domains use <provider>`). Adapter proof
tiers gate adoption only — never the default path. Do not disable, stub, or bypass
`_ensure_url_proxy` / `tools/proxy-helper.sh`: that counts as removal under principle VI and
needs parity evidence plus explicit approval. Read `docs/clean-url-default.md` before
touching specs 037/038/039 or their code. The proxy has no restart policy and runs on demand
(spec 082): `sb up` starts it, `stop_proxy_if_idle` stops it after `down`/`instance delete`
only when no `sandbox-*` stack runs and no wake route exists; unknown keeps it. A remote-only
controller (`controller.local_runtime: none`) refuses local Docker in `compose()` and
`docker_daemon_preflight`; keep new local engine calls behind those choke points.

## Shared checkout and node store

**Shared checkout/node-store changes.** Follow
`specs/044-shared-node-store-and-git-dedup/contracts/workspace-materialization.md` and
`specs/044-shared-node-store-and-git-dedup/contracts/node-store-overlay.md`. Keep every
mutable Git entry private, run source-integrity and legacy byte-identity gates, and leave
old workspaces usable. Node-store opt-in is project-owned and explicit; share only the package
store and keep one dependency-tree child per canonical runtime. Reclaim requires a
read-only exact-family plan plus confirmed apply; never infer a family, emit wildcard/broad
reclaim, take unapproved remote action, or turn estimates into measurement claims.

## Server configuration fragments

**Server configuration fragments.** Web-tier fragments must use `./sb server config`
(`apply`, `list`, `show`, `revert`). Never substitute raw Docker (`docker exec`, `docker cp`),
SSH, or manual vhost editing. Fragments are instance-scoped, validated in isolated containers
(`--network none`, read-only root), and bound to instance incarnation; Apache and Herd are
unsupported. Default show/list/error channels never emit raw fragment content; exact bytes are
emitted only upon explicit `--content` or `--output`. Server config has no unconstrained MCP
tool to protect against unauthorized web-tier routing mutation.

## Shared zone coverage

**Shared zone coverage (partly built).** `sb remote coverage` can plan, enable and show one zone on an nginx remote, and hosted targets use an enabled zone. Fallback route (`sandbox-coverage-<zone>.conf`) is protected from `--remove-route`. `sb host destroy` releases its target's dependent. Disable, repair, cert renewal and fallback removal are not built: do not enable on real zones yet.
