# `sandbox.config.*` reference

## Recovery environment

`RECOVERY_RCLONE_DESTINATION` selects the configured rclone destination for read-only recovery
listing/verification. `RECOVERY_PASSPHRASE` is inherited only for protected capture operations;
never write it to config or pass it as a CLI/MCP argument.

## Controller auto-update (machine config)

`defaults.controller_auto_update` (YAML bool, default `true`) in
`$SANDBOX_HOME/sandbox.local.yml` or `sandbox.yml` turns controller
auto-update off for the machine; `SANDBOX_AUTO_UPDATE=0|1` overrides it per
process. This is machine config, not a `sandbox.config.*` project key. See
[controller-auto-update.md](controller-auto-update.md).

## Tailnet names (machine config)

`sb host tailnet-name` (spec 078) reads one block from
`$SANDBOX_HOME/sandbox.local.yml`. It holds names only, never a token:

```yaml
tailnet_names:
  zones: [example.test]            # required: names must be under one of these
  cloudflare_token:                # required: a broker file source and key name
    source: personal
    key: EXAMPLE_CF_API_TOKEN
  acme_email: ops@example.test     # required: ACME account contact
  acme_server: letsencrypt         # optional: letsencrypt | letsencrypt-staging | https URL
  lego: /opt/homebrew/bin/lego     # optional: default is `lego` on PATH
  lego_sha256: <64 lowercase hex>  # optional: trust a lego outside the known install paths
  wildcard_parents: [tn.example.test]  # optional: names one label below these share one record
```

A name's zone is the longest listed zone it falls under; its Cloudflare id is
looked up at run time. `--acme-server` overrides `acme_server` for one call.
A `lego` outside `/usr/bin`, `/usr/local/bin` or a Homebrew `Cellar/lego/`
is trusted only when its SHA-256 matches `lego_sha256`. A missing block is
`tailnet_name_config_missing`; a malformed one (including a token value
instead of a key name, or an unknown key) is `tailnet_name_config_invalid`.
Each `wildcard_parents` entry must sit below a listed zone; a name exactly one
label below it (`mail-x.tn.example.test`) is served from one DNS-only
`*.tn.example.test` record at the tailnet address instead of its own record.
The key is new: a Sandbox checkout older than it refuses the whole block as
`tailnet_name_config_invalid` (which also stops shared wildcard certificates),
so update every checkout and controller that reads this file first. See
[remote-hosting.md](remote-hosting.md#tailnet-only-hostnames-sb-host-tailnet-name-spec-078).

## Co-tenant guards for hosting (machine config)

A server that also runs another tenant's sites names that tenant's paths and
readiness command in its own `$SANDBOX_HOME/sandbox.local.yml`. The hosting
code reads that file directly, on the machine that runs it:

```yaml
hosting:
  native:
    forbidden_roots: [/srv/tenant-a-data, /etc/tenant-a]  # wp_dir may not be in or under these
  site_baseline:
    guard_check: [/usr/local/bin/tenant-a-site, guard-status, --json]
```

- `hosting.native.forbidden_roots` lists normalised absolute directories other
  than `/`, at most 32. A native target whose `wp_dir` is one of them or under
  one is refused (`native_target_invalid`). `[]` forbids none.
- `hosting.site_baseline.guard_check` is the one readiness command, as an argv
  list, that a manifest's `site_baseline.guard_check` must match exactly. It
  starts with an absolute program path and has at most 16 plain arguments.
  Sandbox runs it in the site's WordPress service.

There is no built-in value. An unset `forbidden_roots` forbids no directory,
so set it on every host that runs native targets beside another tenant. An
unset `guard_check` allows no readiness command for a new site-baseline target:
creating one is refused (`site_baseline_invalid`) until the key is set. Commands
that only re-validate an existing manifest (share, exec, login, follow) skip the
comparison on a machine without the key, and compare it wherever it is set. A `sandbox.local.yml` that cannot be read or parsed, or a key that
is set but invalid, refuses every native target or new site baseline on that
machine.

Where each one is read:

- `guard_check`, when set, is compared every time a manifest is validated
  (apply, target claim, share, exec, login, follow) and when a site-baseline
  target is created. A stored target keeps the
  command it was created with, so changing the setting later does not make it
  unreadable, but any later step that validates its manifest again refuses
  until the manifest matches the new value. A controller that validates a
  manifest locally needs the same value as the server.
- `forbidden_roots` is checked wherever a native `wp_dir` is validated. On a
  joined remote that is the server. A controller that runs `host destroy`,
  `heal` or a login over SSH to a non-joined remote builds the removal command
  itself and checks the roots from its own `sandbox.local.yml`, so give such
  controllers the same `forbidden_roots` as the server.

A plugin repo becomes a **sandbox project** by carrying a `sandbox.config.json`
(or `.yml`) at its root. This is the per-project source of truth in the
MCP-first model — `cd` into the plugin and the tools (or `sandbox init` /
`sandbox ensure`) boot one instance for that directory, tracked in the registry.

There is **no central catalog**; each plugin self-describes here.

## CI jobs side by side (project and machine config)

On one host `sb ci` runs one job at a time. A job that someone names as safe may
run beside one other. Name it in the project's `sandbox.config.*`, by job id:

```json
{ "ci": { "sideBySide": ["app", "admin"] } }
```

or, for a project that cannot carry the setting, in `$SANDBOX_HOME/sandbox.local.yml`
on the host that runs the jobs, as `project/workflow file/job id`:

```yaml
ci:
  side_by_side:
    - my-project/ci.yml/app
    - my-project*/ci.yml/admin   # also checkouts such as my-project-fix-12
```

The project is the name of the checkout's folder, without the `-workspace-<hash>` a
remote adds. `*` works only there. The file is read again for every job, so nothing
has to be restarted.

A name is a promise that Sandbox does not check: the job, and every job it needs,
starts no container, uses no port of the host and calls nothing on the host. It also
runs without `act`'s cache server, so cache steps download again.

A named job still waits its turn, and one line on stderr says why, when it has
`services` or `container`, is a reusable workflow, has a setup action after
`setup-php`, or runs with an instance (`--runtime none` is needed), with more than
3 GB, with other cells in the same checkout or with a network chosen by `--act-arg`
or the host's `actrc`. A list that cannot be read names nothing. See
[decision 0021](decisions/0021-ci-cells-side-by-side.md).

## Public base domain (machine config)

`sb deploy --expose` without `--domain`, MCP `remote_deploy` and
`sb preview create` without `--base-domain` name public hostnames below one
Cloudflare-managed domain, set per machine in `$SANDBOX_HOME/sandbox.local.yml`:

```yaml
hosting:
  public_base_domain: sandbox.example.com   # default-<slug>.sandbox.example.com
```

There is no built-in value. Unset, or a file that cannot be read, refuses with
`public_base_domain_unconfigured` before any remote write; an explicit
`--domain` or `--base-domain` still works.

## Secret organizer groups (machine config)

`sb secrets organize` files keys under built-in groups. A machine adds its own,
and extra `~/.zshrc` exports for `sb secrets migrate` to move, in
`$SANDBOX_HOME/sandbox.local.yml`:

```yaml
secret_organizer:
  groups:
    - identifier: my-plugin-api          # lowercase slug, unique, not a built-in one
      title: My plugin API keys          # one line, at most 80 characters
      blurb: ["Dev and production keys; never cross them."]   # at most 8 lines
      keys: [MY_PLUGIN_LICENSE_KEY]      # exact names
      prefixes: [MY_PLUGIN_API_KEY]      # name prefixes
  zshrc_migrate: [MY_PLUGIN_API_KEY, MY_PLUGIN_API_KEY_DEV]
```

These groups come before the built-in ones and win a tie. Each needs at least one
key or prefix, and every name must be an upper-case environment variable name. A
file that cannot be read or an invalid block refuses `organize`
(`organizer_config_invalid`) and `migrate` before either writes anything.
`docs/examples/sandbox.local.example.yml` shows this block with the other
machine settings; `docs/examples/project-config.example.json` is a project
`sandbox.config.json` to start from.

## Registered secret sources

`secrets.sources` is a strict opt-in catalog. Existing descriptors without
`type` remain file sources; `type: "file"` is equivalent. An Infisical source
registers one exact item:

```jsonc
{
  "secrets": {"sources": {"deploy-api": {
    "type": "infisical",
    "endpoint": "https://infisical.private.example",
    "projectId": "project-id-placeholder",
    "environment": "dev",
    "path": "/",
    "key": "API_TOKEN",
    "clientId": "client-id-placeholder",
    "timeoutSeconds": 10,
    "mcpModes": ["source_info", "keys", "metadata", "validate", "use"]
  }}}
}
```

Every field is non-secret. The endpoint is an HTTPS origin only; userinfo,
query, fragment, redirects, alternate origins, and public fallback are refused.
Selectors cannot be overridden by CLI or MCP. `mcpModes` is the automation
ceiling; provider sources have no mask/reveal, general listing, arbitrary child,
write, delete, rotation, migration, or provider-admin operation.

The Universal Auth client secret lives in the current controller's approved OS
credential store, with a distinct independently revocable credential on each
Linux/macOS controller. Linux requires an existing unlocked Secret Service;
Sandbox never starts or unlocks it. Registration is local validation only.
Placing the credential creates a version-2 approval locator bound to the
canonical project root and endpoint, exact selector, MCP grants, and all fixed use profiles for
that source. Changing any bound field requires explicit credential placement;
old version-1 items are never migrated automatically. Provider credential reads/status,
DNS, and HTTPS work runs in a disposable helper under the source's one total
deadline. Provider values with unsafe control/format characters fail closed.
After placing a credential for changed authority, rotate the provider client
secret and use the approved native credential-store UI to remove obsolete
Sandbox items. Agents must not list or delete keyring entries directly.
Provider role, capacity, project exclusivity, and the Tailscale-private route
are operator-provisioned and require the separate live acceptance in
`docs/secret-inspection.md`.

Every fixed profile is subject to the same direct, wrapper-aware, symlink-aware,
and set-id privilege refusal as `secrets run`. All secret-bearing child process
groups are ended on normal exit, failure, and timeout; detached background
daemons are not a supported profile outcome. Shell/interpreter command strings
remain opaque and must not contain escalation.

## Optional immutable OCI project intent

Feature 049 adds one kind-neutral, untrusted project channel. It applies to both
WordPress and generic Compose descriptors and is absent by default:

```json
{
  "hostingImages": {
    "schema_version": 1,
    "policy_selector": "production-widget",
    "declared_services": ["db", "migrate", "web", "worker"],
    "persistent_services": ["web", "worker"],
    "one_shot_services": ["migrate"]
  }
}
```

Service arrays are unique, bounded, and normalized into canonical order. The project
may narrow a named machine policy. It cannot declare policy authority, an image,
provenance, or the primary service.

`hostingImages` is project-owned and primary-file-only. Sandbox reads it from the
selected primary `sandbox.config.{json,yml,yaml}` in the project root or selected
`.config/sandbox` home. User-global configuration, `sandbox.config.override.*`, and
label-specific files cannot add, inherit, or replace this key. Their copies are ignored.
When the primary key is absent, the normalized descriptor has no `hostingImages` key.

The matching trusted collection is machine-owned under
`hosting.images.policies.<policy_selector>`. Each closed policy carries its own
`authority_id`, positive revision, canonical domain-separated `policy_digest`, target
scope, approved canonical receipt-payload digest, exact GHCR OCI image-manifest and
configuration digests, platform, provenance, `not_required` signature mode, primary
service, and maximum persistent/one-shot partitions. Do not derive the policy or its
digest from project content. An authorized release process must supply the exact
receipt/image facts before machine approval.
Provenance is a closed four-field digest identity: `builder_id`, `workflow_id`,
`invocation_id`, and `materials_digest` are each exact lowercase `sha256` values;
`build_identity` is also a digest. Source repository is a canonical lowercase
owner/repository name with no traversal or dot segments, and source revision is exact
lowercase 40- or 64-hex. These fields cannot carry paths, bare tokens, authorization or
API-key shapes, environment values, diagnostics, URLs, or arbitrary annotations.
Machine normalization issues a private policy token; neither its type nor issuer is
exported by the public image-trust package.

This configuration only enables pure equality verification. It neither loads a
credential nor observes, stages, starts, deploys, or proves an image.

## Generic Compose projects

For non-WordPress projects, set `kind` to `compose` (the aliases `php`, `js`,
`javascript`, `node`, `docker`, `laravel`, `laravel-sail`, and `astro` are
normalized to the same framework-neutral adapter). The project owns its
Compose file and declares the public service and container port:

```json
{
  "kind": "compose",
  "framework": "laravel",
  "compose": {
    "file": "docker-compose.yml",
    "service": "laravel.test",
    "internal_port": 80,
    "health_path": "/",
    "startupTimeoutSeconds": 300,
    "recreateOnEnsure": true
  }
}
```

### `compose.nodeStore` (explicit opt-in; normalization only)

Generic Compose descriptors may declare the node-store flag explicitly:

```json
{
  "compose": {
    "nodeStore": true
  }
}
```

`compose.nodeStore` is a strict boolean. An absent key and `false` both normalize to
`node_store: false` (the default); only `true` normalizes to `node_store: true`. Strings,
numbers, arrays, objects, and `null` are rejected with
`compose.nodeStore must be a boolean` before Sandbox writes an overlay or invokes Docker.
The resolver does not inspect package files, lockfiles, image names, or package scripts.

The value is resolved in the selected project config home with **project → machine → label**
precedence (later layers win when they explicitly provide the key):

1. the committed `sandbox.config.json` / `.yml` / `.yaml` descriptor;
2. the machine-local `sandbox.config.override.{json,yml,yaml}` layer;
3. the supplied label's `sandbox.config.<label>.{json,yml,yaml}` layer.

An absent key in a later layer leaves the earlier value unchanged. A later `false` is an
explicit opt-out/rollback of an inherited `true`.

At this stage the flag is only descriptor normalization: the resolved `node_store` boolean is
returned to the adapter. It does **not** derive a family identity, create or share a named
Docker volume, add a `/sandbox-node` mount or environment variables, or materialize a shared
dependency tree. Those runtime overlay and identity/materialization changes are the separate
Spec 044 T007 work and are not implemented by T006.

The adapter supports `ensure`, `status`, `start`, `stop`, `resume`, `suspend`, `logs`, bounded argv
`exec`, `apply`, and non-destructive `destroy`. Sandbox writes only its
loopback port overlay under `$SANDBOX_HOME/runtime/projects/<instance>/`; it
validates the Compose service name, internal/host port range, health path, label
override, and descriptor roots before writing that overlay or invoking Docker.
does not rewrite the project's Compose file, infer or execute package scripts,
or remove project-owned volumes on destroy. WordPress-only tools (WP-CLI,
database, Mailpit, WordPress filesystem, abilities, snapshots) fail before
their side effects with a capability error.

### Default idle-stop lifecycle

Newly resolved Docker-backed WordPress and generic Compose instances default to
an idle-stop policy after 30 inactive minutes, with request wake enabled. An
explicit `null` or unknown field is rejected. Use `mode: "always_on"` to pin an
instance on.

This default is materialized when an instance is newly ensured or explicitly
reconciled; loading an older registry row never silently opts it into stopping.
The local activation authority quarantines an opted-in route whose host, port,
root, or label metadata is stale, while keeping unrelated valid routes active.
Invalid credentials, aliases, and identity collisions still fail closed rather
than authorizing an ambiguous route.

```json
{
  "instanceLifecycle": {
    "mode": "idle_stop",
    "wakeOnRequest": true,
    "idleAfterSeconds": 1800,
    "wakeTimeoutSeconds": 60,
    "stopGraceSeconds": 30,
    "maxPendingRequests": 32
  }
}
```

`idleAfterSeconds` accepts 60–604800, `wakeTimeoutSeconds` 5–600,
`stopGraceSeconds` 1–120, and `maxPendingRequests` 1–256. All values are strict
integers. `./sb instance suspend <name>` is refused unless the instance opted
into `idle_stop`; `./sb instance resume <name>` starts an already-provisioned
instance and waits for its declared health surface. Suspend uses graceful
Compose `stop` and resume uses Compose `start`, preserving containers, volumes,
ports, and registry identity. These commands provide the lifecycle foundation;
automatic request-triggered wake routing is a separate gateway feature.

`wakeOnRequest` is a strict boolean and defaults to `true`. When enabled,
only a provisioned Docker route with an opaque registry-owned identity may be
placed behind the loopback activation authority and Caddy `forward_auth`.
Cron-enabled WordPress is pinned on and excluded. Herd/native runtimes,
aliases, malformed hosts/ports, and identity collisions fail closed. The authority never receives or replays
the original request; after readiness succeeds, Caddy's existing
`reverse_proxy` sends the original method and body exactly once. The supervised
host-local authority scans eligible routes and requires a live runtime state,
no established backend HTTP/WebSocket connection, no active durable job, and
no bounded WP-CLI activity lease before graceful stop. Missing evidence pins
the route rather than guessing. Existing persisted registry rows without a lifecycle marker remain
always-on until a normal `sb ensure` or `sb apply` reconciliation adopts the
new default. The long-lived supervised process refreshes its route catalog from
the current registry/config on authenticated activation checks and scheduler
cycles; newly created or removed instances therefore do not require a service
restart. Liveness stays independent of registry I/O, while a failed refresh is
fail-closed so stale route credentials are not retained.
For a machine-local opt-in that should survive an apply without
changing a project checkout, place the normalized `instance_lifecycle` and its
generated `activation_route` under that instance in `sandbox.local.yml`. The
instance resolver carries this trusted local declaration through apply
reconciliation; public instance inventory continues to omit route credentials.
This is useful for disposable review/benchmark instances, while durable
instances should be left without the marker (or explicitly set to
`always_on`). Remote activation and function/FaaS adapters remain future gates.

`startupTimeoutSeconds` is the bounded time Sandbox waits for the declared
health endpoint after `ensure` (30–3600 seconds; default 120). Set
`recreateOnEnsure` only when the service boot command must reconcile source- or
lockfile-dependent state, such as dependencies in a named `node_modules`
volume. It force-recreates the service container while preserving its declared
volumes. If the health deadline expires, the durable result includes a bounded
tail of the declared service's Compose logs, the service state and exit code, and
the `sb logs --instance` command. The instance is registered as `pending`, also if
it was `ready` before, so
`sb logs` and `sb instance delete` work on it and the next `sb ensure` continues.

The start before that wait, with its image downloads and builds, has its own limit of
15 minutes. If it runs out, run the command again: finished image layers are kept.
On a server, `sb deploy` still stops the whole start after 5 minutes.

Generic Compose projects can also use the normal registered-remote workflow.
Their declaration must include the public service, internal port, and health path
shown above; `./sb deploy --project-dir /path/to/project --remote NAME --ensure
--expose --domain app.example.com --json` transfers the working tree, ensures the
remote Compose service, probes its health, and routes the declared service over
HTTPS. It does not activate a plugin or run WordPress URL updates.

During provisioning, Sandbox installs every configured plugin before activating
any of them. Active plugins are then ordered by their WordPress `Requires Plugins`
headers. Unrelated active plugins are skipped during plugin activation and all
subsequent theme provisioning commands. This keeps dependency activation
deterministic and prevents onboarding redirects from interfering with
non-interactive startup.

#### Unresolved declared plugins

When a batch fails and a declared plugin is not in its configured state, Sandbox
retries that plugin alone. If it still fails, `sb ensure` and `sb apply` stop with
`managed plugin <action> failed; unresolved declared plugin(s): ...`, then a code,
reason and fix for each plugin (the first three in the text). With `--json`, all of
them are in `error.plugins` as `{plugin, code, reason, fix}`; `error.code` stays
`config_error`. WP-CLI output is never quoted, because it can hold URLs or tokens.

| Code | Meaning |
|---|---|
| `source_missing` | The configured local folder does not exist. On its own this only skips the plugin; it is listed when another plugin fails. |
| `source_not_readable` | A folder on the way to the source is closed to the web user in the container. |
| `no_plugin_file` | No PHP file directly in the folder has a `Plugin Name:` header. |
| `not_visible_in_container` | The source is on the host, but WordPress does not list it. |
| `not_on_wordpress_org` | WordPress.org has no plugin with that slug. |
| `download_failed` | The package could not be downloaded or unpacked. |
| `folder_name_mismatch` | The package installs under a folder name other than the declared slug. |
| `vendor_missing` | The plugin needs `vendor/autoload.php`, which is absent. |
| `missing_dependency` | A plugin named in its `Requires Plugins` header is not active. |
| `requires_php`, `requires_wp` | It needs a newer PHP or WordPress. |
| `fatal_on_load` | It stops with a PHP fatal error. The class, function or file is named when known. |
| `still_active` | It stayed active after deactivation. |
| `wordpress_unavailable` | WP-CLI could not list plugins at all. |
| `unknown` | No recognised cause. The fix is the command that shows the full error. |

Explicit generic initialization is configuration-only. The accepted aliases
are `compose`, `generic`, `astro`, `laravel`, `php`, `node`, and `javascript`:

```bash
sb init --type astro
sb init --type laravel
```

Each form validates or writes an explicit, reviewable Compose descriptor and
prints the next step (`./sb ensure --project-dir ...`). It does not start a
Compose service, run a package script, or provision a test harness. Astro reads
`package.json` and the lockfile/configuration without executing project code,
then writes `sandbox.config.json` and `sandbox.compose.yml`. PHP,
Node/JavaScript, Docker-native, Laravel/Sail, Astro, and similar projects use
the same Compose adapter rather than separate framework runtimes. If a project
already declares a different explicit kind/framework, `sb init --type ...`
fails closed before any runtime action. The CLI also skips automatic migration,
Compose/env regeneration, and shared WP-CLI artifact preparation on this
initialization-only path. The same pre-dispatch boundary applies to any
explicit `sb init --project-dir DIR` (including the legacy WordPress flow), so
the selected project handler owns provisioning and the tooling checkout is not
rewritten first. Resolve the descriptor first, then run `sb ensure` deliberately.

## Resolution order

The loader discovers the common project descriptor and selects `kind` **before**
applying runtime defaults. Missing `kind` is compatibility shorthand for
`"wordpress"`; explicit WordPress and omitted-kind documents normalize the same.
WordPress-only fields are owned by the WordPress schema rather than the common
descriptor. New schemas register through `sandbox.config.registry` and must not
add kind branches to CLI, MCP, registry persistence, or `sandbox_core.py`.

`sandbox_core.load_project_config` remains a compatibility facade for existing
callers, not a new extension API. New application code consumes the descriptor and
runtime services from `sandbox.application.context`. Registry files likewise go
through the project-registry repository so locking, version checks, unknown-field
preservation, identity validation/backfill, and atomic replacement remain consistent.
Schema and adapter registrations also require non-empty, control-free identities,
unique owned kinds, and integer ordering values.

For any project directory, the effective config is resolved as (highest
priority last):

1. built-in defaults (below)
2. **user-global** — `~/.config/sandbox/config.json` (machine-wide; see below)
3. `sandbox.config.json` **or** `sandbox.config.yml` / `.yaml` (canonical, native)
   - `+ sandbox.config.override.{json,yml,yaml}` — gitignored, **deep-merged on top**
   - when neither the repo root nor `.config/sandbox/` contains a primary
     descriptor, the complete family may instead live in
     `$SANDBOX_HOME/projects/<repo-key>/`; the key is derived from the Git
     origin URL, falling back to the Git common directory, so all worktrees
     share it
4. `.wp-env.json` — **import/fallback only** (mapped field-by-field; see below).
   `sandbox init` converts it to a native `sandbox.config.json`.

The project root is found by walking up from the directory to the nearest
`sandbox.config.*` / `.wp-env.json` / `.git`. Paths must live under `$HOME` (or a
`SANDBOX_PROJECT_ROOTS` entry) — `project_dir=/etc` is rejected.

To find the exact shared directory for a checkout without writing anything,
run:

```sh
python3 -c 'from sandbox.config.descriptors import shared_config_home; import sys; print(shared_config_home(sys.argv[1]) or "")' /path/to/repo
```

An in-tree primary descriptor always wins over this shared fallback. Overrides
and per-label files are read only from the selected home, so layers are never
mixed between the working tree and `$SANDBOX_HOME`.

For a plugin that keeps its Sandbox descriptor in another directory inside the
checkout, select it explicitly:

```sh
sb ensure --project-dir /path/to/repo \
  --config-file tooling/sandbox/sandbox.config.json
sb test --project-dir /path/to/repo \
  --config-file tooling/sandbox/sandbox.config.json
sb apply --project-dir /path/to/repo \
  --config-file tooling/sandbox/sandbox.config.json
```

`--config-file` always requires an explicit `--project-dir`. Relative paths are
resolved from that canonical project root. The file must remain inside the
project, must be a regular non-symlink file, and its basename must be exactly
`sandbox.config.json`, `sandbox.config.yml`, or `sandbox.config.yaml`. Its
non-symlink parent directory owns the complete sibling override and per-label
family; every matching family entry must also be a regular non-symlink file
inside that exact directory and the project root.
Explicit selection never mixes with or falls back to root, `.config/sandbox`,
or shared config layers. Paths declared inside the descriptor still resolve
from the project root, not the descriptor directory. CLI and matching MCP
ensure/apply/test operations use the same contract; remote execution forwards
only the validated project-relative selector after deploying the checkout. For a
Compose project, `sb test MODE --remote R --config-file F` creates the instance on
the server from that file, so its `resources` (such as `memoryMB`) apply there too.
Durable `sb test matrix` orchestration does not yet accept this selector and
fails explicitly instead of falling back to another descriptor family.

### User-global config (`$SANDBOX_HOME/config.json`)

A machine-wide layer that applies to **every** project on this machine — declare
a shared dependency once instead of copying it into each repo's
`sandbox.config.override.json`. Same schema as a project config. Lives under the
per-user base `$SANDBOX_HOME` (default `~/sandbox`, spec 009), consolidated with
all other machine-state. `config.yml` / `.yaml` also work. Backward-compat: until
`./sb migrate --apply` runs, the legacy `~/.config/sandbox/config.json`
(honoring `$XDG_CONFIG_HOME`) is still read as a fallback.

`SANDBOX_HOME` is the explicit, highest-priority location selector when it is non-empty.
Without it, both the CLI and MCP read the last verified **absolute** path from the
non-secret, owner-only bootstrap hint `~/.config/sandbox/home` written by
`./sb home <dir>`; a relative, blank, missing, or unreadable hint falls back to
`~/sandbox`. This selector is only a path hint: it never triggers registry migration,
merging, or target discovery. The `./sb home <dir>` command relocates the base and
records the selected path only after
verification, so subsequent CLI and MCP launches continue to agree without exporting
the variable in every shell. A normal first command automatically migrates old
repo/config-only state only when that selected base is empty; if both sides hold state,
Sandbox stops without merging or deleting either source.

A non-empty `SANDBOX_HOME` means Sandbox does not write the legacy
checkout-root `.env`. Instance Compose files still come from the selected state
home. With `SANDBOX_HOME` unset or empty, the legacy compatibility write is
unchanged; other checkout-local state is not covered by this change.

It sits **under** the project in priority:

- **Scalars** (`phpVersion`, `server`, `port`, …): the project wins; the
  user-global value applies only where the project is silent.
- **Lists** (`plugins`, `themes`) and **dicts** (`mappings`,
  `mappings_inactive`, `config`): **UNIONED** — the project's entries are kept
  and the user-global entries are added (project wins on a dict-key clash).

The canonical use is a Pro plugin you always want available but **not** force-
activated — declare it once as `mappings_inactive` so any workspace's FSI /
imports can activate it on demand:

```jsonc
// ~/.config/sandbox/config.json
{
  "mappings_inactive": {
    "wp-content/plugins/elementor-pro": "~/dev/elementor-pro"
  }
}
```

> **Host paths must be absolute or `~`-anchored.** Relative paths in a
> project config resolve against that project's root; in the user-global file
> there is no single project root, so a relative path would resolve
> per-project and is almost never what you want.

Both the `sb` CLI and the MCP server read the merged config (via
`sandbox_core.load_project_config`), so the layer is picked up everywhere with
no per-tool wiring. Test override: point `SANDBOX_USER_CONFIG` at an explicit
file path.

## Schema

```jsonc
{
  // This project's own WordPress plugin slug. Optional, but recommended for
  // git worktrees because legacy plugins:["."] otherwise falls back to the
  // directory name. Canonical plugin-map keys remain authoritative.
  "slug": "my-addon",

  // Plugins — a slug-keyed MAP (the canonical form, spec 010). The KEY is the
  // authoritative install slug (worktree-proof). The value sets SOURCE and/or
  // STATE; see "Plugins (the slug-keyed map)" below for the full rules.
  //   "<slug>": true            → org, install + activate
  //   "<slug>": false           → org, install but inactive
  //   "<slug>": "."|"~/x"|"/abs"→ local source, active
  //   "<slug>": "https://…zip"  → zip source, active
  //   "<slug>": { "path"|"zip"|"source", "active", "onDemand" }  → full control
  "plugins": {
    "my-addon":  ".",          // this repo, active (slug = the key, not the dir)
    "query-monitor": false,    // wp.org, installed inactive; qm_capture activates it
    "mcp-adapter": "https://github.com/WordPress/mcp-adapter/releases/download/v0.5.0/mcp-adapter.zip",
    "elementor": true,         // wp.org, active
    "elementor-pro": { "path": "~/dev/elementor-pro", "onDemand": true }
  },

  // Themes to install; the FIRST entry is activated. A wp.org slug, a zip URL,
  // or a local path (symlinked in). (Themes stay a separate list.)
  "themes": [],

  // Version pins. null → wordpress:latest (no implicit pin). Quote them so
  // YAML/JSON don't coerce "8.1" to a float. LEAVE wpVersion null unless you
  // need one exact WordPress build — a pin is EXACT, so "7.0" is the 7.0.0
  // release, not the newest 7.0.x. See "Version pins" below.
  "phpVersion": null,   // e.g. "8.1" — resolves server-aware (see below)
  "wpVersion":  null,   // e.g. "6.4.3" — new installs use latest; apply preserves an existing core

  // false | true | "subdirectory" | "subdomain". true = subdirectory (the
  // baseline that works on localhost:<port>). See "Multisite" below.
  "multisite": false,

  // Extra hostnames this instance also answers on. Bare hostnames only — no
  // scheme, port, path, or wildcard. See "Aliases" below.
  "aliases": [],

  // Web stack. apache/nginx/litespeed are docker (only the compose web tier
  // differs); "herd" is HOST-native (Laravel Herd + host MySQL — see below).
  // Declaring a change to server on an existing instance is refused by `apply`
  // and `ensure` (apply_server_change_refused); omitting it preserves the live
  // server rather than reverting to nginx. Use `sb server <name> <server>`.
  "server": "nginx",    // nginx (default) | apache | litespeed | herd

  // Scoped local hostname policy. Omission defaults new identity to .test;
  // persisted .tst identities remain unchanged. .local is rejected for new
  // names and public suffixes are verify-only (never locally shadowed).
  // `ingress`/`strategy` omitted => the DEFAULT provider: Sandbox's own
  // Docker/Caddy proxy + Sandbox-owned DNS. Naming an adapter opts in to host
  // adoption; switch anytime with `./sb domains use <provider>`.
  // See docs/clean-url-default.md.
  "domains": {
    "enabled": false,
    "tld": "test",
    "hostname": null,
    "ingress": null,
    "strategy": null,
    "wildcard": false
  },

  // wp-config.php constants, applied with their JSON types (bool/int/string/
  // null). See "wp-config constants" below.
  "config": { "WP_DEBUG": true },

  // Scheduled WordPress events are opt-in. Web-triggered cron is disabled for
  // every runtime by default; managed-native uses an isolated five-minute
  // runner when enabled.
  "wpCron": { "enabled": false },

  // Preferred WordPress port. null → auto-assigned from the free range.
  "port": null,

  // Publish the instance's ports on every network interface instead of
  // 127.0.0.1 only. Off by default. See "Network exposure" below.
  "exposeToNetwork": false,

  // Test environment. auto selects unit only for unambiguous Brain/Monkey-only
  // evidence; unknown, mixed, and WordPress-marked projects use integration.
  "tests": { "suite": "auto" },  // auto | unit | integration

  // Jobs (by id) that `sb ci run --runtime none` may run beside another project's job.
  // Naming a job promises that it starts no container and calls nothing on the host.
  // Empty by default. See "CI jobs side by side" below.
  "ci": { "sideBySide": [] }
}
```

A state-only declaration inherits a lower-precedence source for the same slug.
For example, `"mcp-adapter": false` retains Sandbox's built-in GitHub ZIP
source and changes only the state to installed-but-inactive. It does not turn
`mcp-adapter` into a WordPress.org lookup, and `false` does not mean
"disabled" or "skip installation." Use `onDemand: true` when installation
must be deferred.

HTTP(S) plugin and theme ZIP declarations are network package sources, not
local filesystem mappings. They never participate in Docker source-mount
attestation. Relative paths, absolute paths, `~` paths, and `.` remain local
sources and must exist and be readable before a ready instance can be reused.

`sb apply` reconciles only the web tier with `--no-deps`; it never creates
or replaces the database volume. Before writing generated config, apply proves
that the existing `db` service is running. If the whole stack is stopped and its
database volume exists, apply starts it once, as `sb ensure` does; if that fails,
the refusal says why. A stopped stack whose database volume cannot be confirmed,
and a web tier that runs while its database is missing or stopped, are refused
with the exact instance identity: apply never creates a database behind a site.

All fields are optional; omitted fields take the defaults above.

### Test modes

`sandbox test` accepts an optional `auto`, `unit`, or `integration` mode. An explicit
mode overrides `tests.suite`; otherwise `auto` performs bounded, read-only inspection
of project-local PHPUnit/Composer/test files. WordPress markers, mixed markers,
unknown projects, and unsafe paths fail closed to integration. Unit mode skips the
WordPress test suite, polyfills, isolated test database, and `WP_TESTS_*` environment;
integration mode retains the existing externally provisioned harness. `--provision-only`
is integration-only.

### Remote deploy path (`deploySlug`)

A remote deploy publishes a checkout to `<remote SANDBOX_HOME>/deploy-src/<name>`.
For a Compose project, Sandbox uses `deploySlug` first, then the configured
`slug`, then the Git primary checkout's directory name for linked worktrees.
Worktrees linked to a bare repository use its directory name without the
`.git` suffix. A standalone directory uses its own name. WordPress uses `deploySlug` or the
checkout's directory name. Its plugin `slug` has a separate purpose.

Set `"deploySlug": "guided-setup"` to select the deployment tree, source lock,
and derived remote workspace and instance. Two checkouts with the same resolved
name share that binding. To retain a Compose deployment previously made from a
linked worktree under its directory name, set `deploySlug` to that existing
name before deploying again. Existing remote trees stay where they are.
Use at most 63 lowercase letters, numbers, hyphens, or underscores, starting
with a letter or number. Compose also accepts dots, including in legacy names
such as `example.test`.

### Project slug

`slug` names the plugin represented by this project checkout. It is used only
for legacy self references such as `plugins: ["."]`; with `"slug": "my-addon"`,
that legacy entry installs the current checkout at
`wp-content/plugins/my-addon` even if the worktree directory is named
`my-addon-fix-123`.

The canonical `plugins` map does not need top-level `slug` because its key is
already the install slug:

```jsonc
{
  "plugins": {
    "my-addon": "."
  }
}
```

If `slug` is omitted, `plugins: ["."]` keeps its old behavior and uses the
project directory name.

## Plugins (the slug-keyed map)

`plugins` is a **map keyed by plugin slug** (spec 010). Each entry decouples two
orthogonal axes:

- **source** — where the code comes from: a wp.org/registry slug (default), a zip
  URL, or a **local path** (overrides org with your checkout).
- **state** — `active` · `inactive` · `on-demand` (lazy; not installed until
  something requests the slug).

The **key is the authoritative slug**, so a local source installs under the right
slug even from a git worktree whose directory name differs. Canonical keys must
be lowercase WordPress slugs (`a-z`, `0-9`, `-`, `_`) and cannot contain a path
or traversal segment. Object entries accept only `path`, `zip`, `source`,
`active`, and `onDemand`; their values are validated rather than coerced.

New `sandbox init` scaffolds include the current project (`"."`), Query Monitor
(installed but inactive until the first QM capture), Plugin Check, and the official
WordPress MCP Adapter release zip by default. The scaffold never copies the merged
user-global source catalog into project declarations; catalog-only Pro plugins remain
resolved on demand and are not activated by the first ensure. Replace the
`plugins` field in a project config with a smaller map/list if that project
should not install those development helpers.

The exact resolved `--project-dir` is init's maximum root boundary. With no explicit
path, the exact current directory is the boundary. A fresh directory therefore starts
from reviewed defaults even when an ancestor contains `.git` or another Sandbox
descriptor; init never writes above the selected target. The user home itself is not a
valid init target.

Before a descriptor exists, `sb ensure --project-dir DIR` applies the same
self-mapping automatically when `DIR` contains a root-level PHP file with a
WordPress `Plugin Name` header. The header's `Text Domain` (or, if absent, the
header file stem) becomes the install slug, so a detached worktree is wired
without trusting its directory basename. Non-plugin and generic Compose roots
do not receive a synthetic plugin mapping; run `sb init` to create an explicit
descriptor when more control is needed.

### Value shorthands

| Value | Means |
|-------|-------|
| `true` | state: **active** (source unset → resolved) |
| `false` | state: **inactive**, installed (source unset → resolved) |
| `"."` / `"~/x"` / `"../x"` / `"/abs"` | source: **local path** (state unset) |
| `"https://….zip"` | source: **zip** (state unset) |
| `{ "path"\|"zip"\|"source", "active"?, "onDemand"? }` | full control (exactly one source) |

A boolean sets **only state**; a string sets **only source**. "From org" is never
stamped by a shorthand — it's the **final fallback** when no layer set a source.

### Merge across layers (no clobbering)

The map is resolved by **normalize-then-field-merge**, never whole-value replace.
Each layer (user-global → project → `sandbox.config.override.json`) is normalized
to `{source?, active?, onDemand?}` with unset fields left UNSET, then merged
**per field** (a higher layer wins only on the fields it sets). So a machine
override that changes one plugin's source keeps every other plugin and field
intact — and `project: true` + `override/catalog: "<path>"` resolves to
**active, from that path** (both kept; org fallback not applied).

### User-global = source catalog

The user-global `$SANDBOX_HOME/config.json` is a machine-wide **source catalog**:
list every local checkout once.

```jsonc
// $SANDBOX_HOME/config.json
"plugins": {
  "my-plugin":     "~/Sites/git/my-plugin",       // source only → on-demand; NOT auto-enabled
  "elementor-pro": "~/dev/elementor-pro",
  "query-monitor": { "active": true }             // explicit active → force-on in EVERY instance
}
```

A bare path in the catalog **never enables** a plugin on its own — it only says
*where* the code is. A plugin is enabled for an instance only when the **project**
declares its slug (then its source resolves from the catalog), it's pulled
**on-demand**, or the catalog entry sets `active: true` explicitly.

### On-demand (lazy local plugins)

`{ "path": "…", "onDemand": true }` (or a catalog-only path) is **not installed**
at provision. When a plugin's own dependency installer, `wp plugin install <slug>`, or the
wp-admin "Add Plugin" flow requests that slug, the sandbox serves your **local
copy** (no download) via a mu-plugin (`plugins_api` + `upgrader_pre_download`,
zipping the local dir to a throwaway temp copy). A wp-admin screen — **Plugins →
Sandbox On-Demand** — lists on-demand plugins with a one-click "Install from
local" button.

On a remote host the same page is populated by mirroring the machine's Pro store
(`defaults.pro_plugins_home`, default `~/Sites/plugins-pro`) with
`./sb remote plugins <name>` — or automatically by `./sb deploy`. It copies the store
to `<remote $SANDBOX_HOME>/plugins-pro` and merges those slugs as bare paths into the
remote user-global catalog, so every instance on that host resolves them on demand.
See `docs/remote-hosting.md` → "Pro plugins on the remote host".

### Hosting stack templates

A `sandbox.hosting.yml` with a top-level `stack:` block (`slug` pattern, `ports`
names) is a template for `sb host stack up`; plain `sb host` commands refuse it with
`stack_template_requires_stack_up`. `sb host logs|status|diagnose|exec --target
<project>/<environment>` (or `--name <slug>`) resolve a recorded stack to its rendered
manifest instead. Rendered stacks live on the controller under
`$SANDBOX_HOME/runtime/stacks/` (`registry.json`, plus `<slug>/sandbox.hosting.yml` and
`<slug>/source/` worktrees). `deploy.allowed_branches` accepts shell globs. See
`docs/remote-hosting.md` → "Stack templates".

If an on-demand local path disappears after provisioning, it remains registered
so the install interception returns a clear local-source error. Sandbox never
falls back to downloading that configured slug from the registry. Re-provisioning
also reconciles declared plugins from active to inactive or on-demand by
deactivating that declared slug; unrelated user-installed plugins are untouched.

Every managed `plugin install`, `plugin activate`, and `plugin deactivate` batch
is captured with its exit status. A non-zero result is tolerated only when a
bounded follow-up `plugin list --format=json` observation proves every declared
slug is already in its requested final state (including a harmless idempotent
no-op). If any declared slug is missing or has the wrong active/inactive state,
provisioning fails with a sanitized configuration error that names the
unresolved slugs and does not persist a `ready` registry record; the pending
identity remains available for a later retry. This prevents a missing dependency
such as Elementor from being reported as a ready instance after an activation
batch partially failed.

The generated Apache and Nginx/FPM stacks also reconcile ownership of
`wp-content/plugins` during bootstrap. This keeps the WordPress web user able to
create a new plugin directory for ordinary wp.org and wp-admin installs on the
bind-mounted development tree. When a managed local plugin replaces an existing
real directory, the rewire path removes only that exact directory and retries
mode-only permission failures with owner-write bits on the failed entry and its
immediate parent; it does not run broad `chown` or privileged cleanup.

### Plugin source mounts

Generated local source binds are read-only inside every WordPress execution
service. This includes `defaults.plugins_home` and local plugin, theme, and
legacy mapping sources emitted as `extra_mounts`; the Nginx static sidecar uses
the same read-only source view. WordPress updater/editor writes to a local
source therefore fail by design, while edits made in the host checkout remain
visible immediately. WP.org and ZIP installs still write to the writable
runtime WordPress tree (`runtime/wp-<instance>`), including its `wp-content`
state, uploads, and cache directories; the shared download caches remain
writable as well.

For a remote checkout directly under `$SANDBOX_HOME/deploy-src/`, a nested
WordPress source is visible through a read-only bind of its top-level directory
in that checkout. A refresh keeps that directory's inode while replacing its
contents, so WordPress can follow its existing plugin link to the refreshed source.
Run `sb apply --project-dir <remote-project-dir>` on the remote once for instances
created with the old nested binds, or when a mounted top-level directory is removed
and later restored. Source paths outside the checkout keep their own bind scope.

For a declared local source with a `vendor/` symlink, Sandbox resolves an
existing readable target and adds a separate read-only bind when no declared
source mount already contains it. This keeps Composer autoload paths visible
inside the container. If the target is missing, cannot be resolved, or remains
outside the generated Compose mounts, Sandbox prints a warning and leaves the
link unchanged. On an already-ready instance, a newly required target changes
the source mount policy; `ensure` refuses with `instance_mount_drift` without
mutation and directs the operator to `sb apply` to reconcile it. Apply also
removes a mount the project does not declare. To keep a paired plugin mounted, for
example a free plugin next to its pro add-on, add its path to `plugins` first; the
refusal says so when it finds such a mount.

The local runtime also sets WordPress `FS_METHOD` to `direct` and repairs the
parent `wp-content` directory during bootstrap. This prevents wp-admin and
plugin dependency installs from falling back to unavailable FTP/SSH
credentials when the bind mount starts with host-owned directories.

### Legacy keys (deprecated sugar)

The pre-010 keys still work, translated into the map at load time, preserving
their exact behavior — but emit a one-line deprecation hint:

| Legacy | Equivalent map entry |
|--------|----------------------|
| `plugins: [".", "slug", "/path", "…zip"]` | array form → install + activate |
| `mappings: { "wp-content/plugins/<slug>": "/p" }` | `"<slug>": { "path": "/p", "active": true }` |
| `mappings_inactive: { "wp-content/plugins/<slug>": "/p" }` | `"<slug>": { "path": "/p", "active": false }` |

Non-plugin `mappings` (other wp-paths, e.g. `wp-content/mu-plugins/…`) are
unchanged. If a slug appears in both a legacy key and the map, the **map wins**
(with a warning). Prefer the map for new configs; the legacy keys will be removed
in a later release once the map is proven.

> Per-plugin example configs live in each plugin repo
> (`sandbox.config.override.example.json`); migrate those to the map form, e.g.
> `{ "plugins": { "my-plugin": "/Users/you/Sites/git/my-plugin" } }`.

### Version pins — pin PHP freely, pin WordPress deliberately

`wpVersion` is an **exact** version, never a version *line*: `"7.0"` installs the
7.0.0 release and stays there, it does **not** track 7.0.4. Leave it `null` (the
default) unless the work genuinely needs one exact build — reproducing a
version-specific report, or a regression bisect. Everything else (feature work,
plugin development, "match the user's stack") wants an unpinned, current
WordPress. `phpVersion` is different: PHP is a real compatibility variable and
pinning it costs nothing, so pin it whenever the target PHP matters.

A pin that is no longer wanted is not a request to mutate an existing site:
delete it and `./sb apply --project-dir <DIR>` preserves the live core. Set an
explicit new `wpVersion`, or recreate the instance, when a core move is wanted.
`sb init` and `sb ensure` never re-version an existing instance: they install
WordPress when the site is not installed, and warn on version drift. Run
`./sb apply --project-dir <DIR>` to move core to the pin.

`phpVersion` maps to the right image **per server**; `wpVersion` never enters an
image tag at all:

| server | image (php pinned) | where `wpVersion` acts |
|---|---|---|
| `apache` | `wordpress:php<php>` | `wp core download --version=<wp>` at install; unpinned uses the direct official latest archive |
| `nginx` | `wordpress:php<php>-fpm` | `wp core download --version=<wp>` at install; unpinned uses the direct official latest archive |
| `litespeed` | `litespeedtech/openlitespeed:<release>-lsphp<php_nodot>` | `wp core download --version=<wp>` at install; unpinned uses the direct official latest archive |
| `herd` | host PHP via `herd isolate php@<php>` (web) + `php<MM>` binary (CLI/phpunit) | host `wp core download --version=<wp>` at install; unpinned uses the direct official latest archive |

OpenLiteSpeed uses release 1.8.1 for PHP 7.4 and 8.0, release 1.8.4 for PHP 8.4
and 8.5, and release 1.8.2 by default, including PHP 8.3. The release must
publish an image for the requested PHP version and host architecture.

The WP version is deliberately kept OUT of the image tag (the @wordpress/env
approach): a PHP-only base image plus an in-container core download avoids
`manifest unknown` errors for patch-level tags Docker Hub never published
(`wordpress:6.9.4-php8.1`), and keeps every server stack on ONE download path.
Apache and nginx wait for their official WordPress image to finish seeding the
bind-mounted `/var/www/html` before that download replaces it. OpenLiteSpeed
ships no WordPress core, so Sandbox skips that seed wait, repairs its actual
`/var/www/vhosts/localhost/html` docroot to the lsphp `1000:1000` owner, and
downloads core directly. This also lets `ensure` resume an earlier LiteSpeed
bootstrap whose reachable container still has an empty document root.
When `wpVersion` is omitted, that bootstrap passes
`https://wordpress.org/latest.tar.gz` directly to WP-CLI instead of first
calling the WordPress.org version-check API; WP-CLI still performs its normal
archive and checksum handling. A pinned `wpVersion` continues to use the
version-specific WP-CLI download and cache path.

The wp-cli container (where `sandbox test` runs composer + phpunit) follows the
PHP pin (`wordpress:cli-php<php>`), so tests execute on the project's PHP. The
cloned WP test suite also matches `wpVersion` (trunk when unpinned). On `herd`,
`phpVersion` is **authoritative for both tiers**: the web tier is pinned via
`herd isolate php@<v> --site <instance>` (run after `herd secure`, then verified
against `herd isolated` and retried once), and CLI + phpunit run the
version-specific Herd binary (`8.1` → `<Herd bin>/php81`). The generic host
`php` and `herd which-php` report Herd's *default* version, not the isolated
one, so resolving the `php<MM>` binary from the pin is what makes `sb wp …`,
`sb test`, and the MCP `wp_cli`/`wp_exec` honor `phpVersion`. Unpinned (or a PHP
Herd doesn't ship) falls back to the default host `php` rather than aborting.

### WordPress PHP extension requirements

New WordPress scaffolds declare the immutable `wordpress@1` profile. Existing
projects that omit `phpExtensions` retain their previous images and behavior.
When a project adds or changes the field, `sb apply` recalculates the complete
child-image plan; it does not reuse a stale digest from the prior instance
configuration. Parent image digests may still be reused when their image
references are unchanged.

```json
{
  "phpVersion": "8.3",
  "phpExtensions": {
    "profile": "wordpress@1",
    "extensions": {
      "gd": true,
      "intl": "8.3.*"
    }
  }
}
```

Values may be `true`, `false`, an exact/`X.Y.*`/`php` version constraint, or
`{"state":"enabled|disabled","version":"..."}`. Unknown extensions and
unsupported provisioning/disable requests fail before the runtime is changed.
`wordpress@1` asserts curl, DOM, Exif, Fileinfo, Hash, JSON, Mbstring, MySQLi,
OpenSSL, PCRE, and XML, and selects the allowlisted GD child-image recipe when
neither GD nor Imagick is named. Sandbox pins official WordPress web and WP-CLI
parents by registry digest, builds content-addressed child images below
`$SANDBOX_HOME/runtime/build/php-extensions/`, and verifies the requirement in
web, WP-CLI, bounded-exec, and PHPUnit planes.
When `sb up --instance NAME` resumes an existing WordPress instance with
`phpExtensions`, it verifies or rebuilds the child images from the persisted
plan before starting Compose. If preparation fails, the command returns
`php_extension_image_prepare_failed` without starting the stack; any image
already built remains available for the next retry.

During `sb migrate --apply`, automatic first-run migration, or `sb home <dir>`,
the persisted extension requirement and digest metadata move with the other
pure state. The generated `runtime/build/php-extensions/` contexts are excluded
from that copy, removed from the old base only after the pure-data verification
passes, and recreated at the destination with the side-effect-free planner and
materializer for Apache/nginx instances. Migration never pulls parent images,
builds child images, or probes a runtime. Database volumes remain outside the
base, and existing uploads, snapshots, and project files are preserved
byte-for-byte.

Compose auto-provisioning is deliberately narrow in v1. GD, Intl, Zip, and the
other checked-in core recipes are supported for official Apache/nginx parents.
Imagick and Xdebug are observation-only for Compose: if requested but absent,
Sandbox returns `unsupported_provisioning` rather than invoking PECL or accepting
a package/URL. Managed-native may resolve Imagick only through its separately
approved signed-APT package plan. Generic Compose, LiteSpeed, Herd, Valet, custom
images, arbitrary packages, URLs, Dockerfiles, shell fragments, and unknown/global
INI mutation are never auto-modified by this field.

`sb status` / `sb status --json` and `sb doctor` / `sb doctor --json` use the
same canonical extension report and process result. JSON mode writes exactly one
document to stdout and exits nonzero after emitting it when an extension check
fails; a valid nonzero remote status document is forwarded with the same result.
The report includes the profile, catalog revision/digest, canonical requirements,
resolution digest, every web/WP-CLI/bounded-exec/PHPUnit observation, readiness,
drift, and staleness. A build digest appears only when its read-only cache receipt
is complete. Provenance is limited to recipe-catalog and parent digests plus
allowlisted recipe IDs; raw probe stdout/stderr, context paths, image URLs,
commands, shell fragments, and unrelated or arbitrary project values are never
reported.

Extension failures use the stable codes `missing`, `version_mismatch`,
`version_unobservable`, `unsupported_provisioning`, `unsupported_disable`, and
`plane_drift`. Projects that omit `phpExtensions` retain the legacy status shape.
`sb apply` rebuilds only
the WordPress web tier (`wp` plus nginx when selected); DB, Mailpit, uploads,
snapshots, and project files are preserved.

If apply finds that an existing instance has no running `db` service, it fails
closed and does not create or replace the database volume. Restore that named
instance with `sb up --instance NAME` or a snapshot. For a disposable review,
use a new label instead: `sb ensure --project-dir DIR --label recovery
--create --local`; this provisions a separate database without touching the
stale instance.
Status JSON omits credential-like fields and redacts `sandbox_autologin` values.

## Host driver (`server: "herd"`)

`server: "herd"` provisions the instance on **host PHP via Laravel Herd + host
MySQL (DBngin)** instead of Docker — same `sandbox.config.json`, same `sb`/MCP
toolchain. It's a per-machine choice, so it belongs in the gitignored
`sandbox.config.override.json` rather than the shared config. Docker stays
canonical; macOS/Windows only (wherever Herd runs).

What provisioning does: the WP install lives at the usual
`runtime/wp-<instance>/`, served by `herd link` at `https://<instance>.test`
(`herd secure` runs automatically; `herd isolate php@<v> --site <instance>`
applies the `phpVersion` pin to the web tier — run AFTER secure so the site is
registered, then verified+retried). The database is `sandbox_<instance>` on host
MySQL (`127.0.0.1:3306`, `root`, no password — override via
`SANDBOX_HERD_DB_HOST/PORT/USER/PASSWORD`; Herd CLI path via
`SANDBOX_HERD_CLI`). Because the WP dir is the canonical `runtime/wp-<i>`,
`tail_log` / `fs_*` / plugin+mapping symlinks work unchanged.

Same end-state as docker: `config` constants (pinned literal via
`wp config set` — the host wp-config is stable, nothing regenerates it),
`multisite` (`multisite-convert`, constants written literally), `themes`,
`plugins`, `mappings`, app password, autologin. `sb test` runs the SAME cached
WP suite + phpunit.phar on the **pinned** host PHP against a per-instance tests
DB (`sandbox_<instance>_tests`). The MCP tools (`wp_cli`, `db_query`, `wp_exec`,
`tail_log`, …) route to the host transparently and also honor the pin —
`wp_cli` runs `<php<MM>> <wp.phar>`, and `wp_exec` prepends a per-instance shim
dir (`runtime/herd-shims/<instance>/`) to PATH so bare `php`/`wp`/composer
resolve to the pinned version. `sb apply --project-dir` reconciles in place
(re-pins constants instead of recreating a web tier).

Not supported on herd (v1): snapshots/restore, Xdebug toggling, Mailpit
capture (`mail_list` stays empty — no mailpit host), `./sb server` hot
switching (docker↔herd is a re-provision: change `server` + `./sb instance
delete` + `./sb ensure`), `.tst` domains/`sb secure` (Herd owns `.test` TLS),
and subdomain-multisite sub-hosts. `./sb instance delete` tears down fully:
drops both host DBs, `herd unisolate` + `unsecure` + `unlink`, removes the WP
dir and the `runtime/herd-shims/<instance>/` shims.

## wp-config constants (`config`)

Each `config` entry becomes a typed PHP `define()` rendered into the
instance's `WORDPRESS_CONFIG_EXTRA` compose env — on **both** the web tier and
the wp-cli service, so `wp eval`/tests see the same constants the site runs
with. Because the constants live in the generated compose file (not in
`wp-config.php`, which the official image's entrypoint regenerates from env on
every container start), they survive `sb down` / `sb up`. Sandbox defaults
(`WP_DEBUG_LOG`, `WP_DEBUG_DISPLAY`, `SCRIPT_DEBUG`,
`WP_ENVIRONMENT_TYPE: "local"`, and `DISABLE_WP_CRON: true`) apply first;
project entries override them key-by-key.

Two special cases:

- `WP_DEBUG` maps to the `WORDPRESS_DEBUG` env var (the image defines the
  constant from it before the extra block runs). It defaults to **true** in
  the sandbox; set `"WP_DEBUG": false` to turn it off.
- `DISABLE_WP_CRON` defaults to **true** so an idle instance does not schedule
  work on ordinary page requests. Prefer `wpCron: {"enabled": true}` for a
  project that needs scheduled events. The older
  `config.DISABLE_WP_CRON: false` spelling remains a compatibility alias when
  `wpCron` is omitted; if both spellings are present, they must describe the
  same effective setting. Set `wpCron.enabled` in `sandbox.config.json` and
  reconcile it with `./sb apply`; do not manually add `DISABLE_WP_CRON` with
  `wp config set`, which can write a duplicate constant into generated
  `wp-config.php`. On the default Apache and Nginx/FPM Compose servers, Sandbox
  supplies the constant through `WORDPRESS_CONFIG_EXTRA`. OpenLiteSpeed manages
  its required literal writes through the runtime-specific sync described
  below. Managed-native uses the same policy for its isolated five-minute
  scheduler and never enables both triggers.
- On a **litespeed** instance the constants are additionally written as
  literals via `wp config set` (lsphp runs via suExec and can't read the
  container env; the OLS image doesn't regenerate `wp-config.php`, so the
  literals persist). This happens on install and on `./sb server <name>
  litespeed`.

Every define is `defined()`-guarded, so a literal constant already present in
`wp-config.php` never double-defines.

Config changes apply **in place** with `./sb apply --project-dir <DIR>` (MCP:
`apply_config`) — it re-renders compose and recreates only the web tier, so the
new constants take effect **without dropping the DB or uploads**. This is the
non-destructive alternative to `recreate_instance` / `./sb instance delete` +
`ensure`. Both version pins apply: a `phpVersion` change lands because the web
tier is force-recreated against the new image, and a `wpVersion` change (or a
REMOVED pin) lands because apply reconciles WordPress core itself. See
**In-place reconcile (`sb apply`)** below.

## Object-cache services (`objectCache`)

```json
{ "objectCache": { "redis": true, "memcached": true } }
```

Adds a `redis` (`redis:7.4-alpine`, 128 MB LRU, no persistence) and/or a
`memcached` (`memcached:1.6-alpine`, 64 MB) service to the instance's Compose
project. They are reachable from WordPress as `redis:6379` and
`memcached:11211` and publish no host port. Each is capped at half a CPU.
Point the plugin at them through `config`, for example
`"config": {"WP_REDIS_HOST": "redis"}`. On an existing instance, run
`./sb apply --project-dir <DIR>` to save the change, then
`./sb up --project-dir <DIR>` to start the enabled services and remove disabled
ones. A fresh Docker WordPress instance starts the enabled services on its
first boot.

The official WordPress images do not ship the `redis`, `memcached` or `relay`
PHP extensions, and Sandbox builds extensions only from official packages, so
a plugin that needs one of them (rather than a pure-PHP client) cannot use the
service yet. See `docs/research/qa-testing-parity.md`.

## Network exposure (`exposeToNetwork`)

Every port a WordPress instance publishes is bound to `127.0.0.1` by default,
so only this machine can reach it:

| Service | Host port | Container port |
|---|---|---|
| WordPress web server (`wp` on apache/litespeed, `nginx` on nginx) | `wordpress_port` | 80 |
| OpenLiteSpeed WebAdmin console (litespeed only) | `wordpress_port` + 1000 | 7080 |
| MariaDB (`db`) | `db_port` | 3306 |
| Mailpit web inbox (`mailpit`) | `mailpit_port` | 8025 |
| Mailpit SMTP (`mailpit`) | random | 1025 |

Generic Compose instances (`kind: "compose"`) already publish their web
service on `127.0.0.1` and ignore `exposeToNetwork`. Herd serves through the
host and publishes nothing.

Containers in the stack still talk to each other by service name (`db:3306`,
`mailpit:1025`, `wp:9000`) on the stack's own Docker network; that does not go
through a published port and is unchanged.

### Linux and `host.docker.internal`

The clean-URL proxy, `sb ci` job containers and the loopback mu-plugin reach
an instance through `host.docker.internal`. Docker Desktop and OrbStack
forward that name to the host's loopback, so `127.0.0.1` is enough there.

On Linux the name resolves to the gateway of Docker's `docker0` bridge
(usually `172.17.0.1`), so the web server port (`wordpress_port`) is also
published on that address when this host owns it. MariaDB, Mailpit and the
OpenLiteSpeed console stay on `127.0.0.1` only: nothing reaches them through
`host.docker.internal`. In a default Docker setup the gateway address is not
reachable from the LAN; a neighbour that routes it to this host could still
try, so do not treat it as a firewall. Sandbox leaves the gateway out, keeps
the web port on `127.0.0.1` only and prints one `note:` line saying why, when:

- the default bridge uses another interface (dockerd `"bridge": "br0"`, which
  usually carries the LAN address),
- the host does not own the gateway (rootless Docker, Docker Desktop on Linux,
  WSL2 with Docker Desktop, Colima and other VM engines), or
- the gateway cannot be read (the engine is not running).

In those cases the clean-URL proxy and `sb ci` cannot reach the instance
through `host.docker.internal`; use `http://localhost:<port>` on the host. A
daemon with a custom `host-gateway-ip` points `host.docker.internal` at an
address Sandbox does not publish on, with the same effect. The lookup runs at
most once a minute per process.

Docker Engine before 28.0 lets a host on the same layer-2 segment reach ports
published on `127.0.0.1` too (Docker's own port-publishing notes). Update the
engine for the loopback binding to keep LAN neighbours out.

### Opting in

To let other machines on the network reach one instance (a phone on the same
Wi-Fi, a shared demo), the project opts in:

```jsonc
// sandbox.config.override.json (keep it out of Git), or sandbox.config.json
{ "exposeToNetwork": true }
```

- Only the project's own files count: `sandbox.config.json`, its override and
  its label files. The machine-wide `$SANDBOX_HOME/config.json` cannot turn it
  on; a value there is ignored with one `note:` line.
- The value must be `true` or `false`. Anything else is refused when the
  project config is read, before `ensure` or `apply` writes anything;
  `sb ensure --json` and the MCP `ensure_instance` tool report it as
  `expose_to_network_invalid`. Every other command that reads that project's
  config (status, test, MCP tools) fails the same way until it is fixed.
- A copy that `sb deploy` placed on a remote host (under
  `$SANDBOX_HOME/deploy-src/`) never exposes, even with `true` in the
  committed file: on a server, every interface usually includes the internet.
  There is no separate way to ask for that.
- Sandbox does not add the override file to the project's `.gitignore`; make
  sure the project ignores it, or the setting is committed for every clone.

With `true`, the ports are published without a host address, which Docker
opens on every interface, as Sandbox did before this default. That includes
the database (user `wp`, password `wp`; root password `root`) and the Mailpit
inbox, so use it only on a network you trust. `sb up` and `sb apply` print a
`note:` line whenever they start or recreate an exposed instance.

WordPress still builds its links from its stored site address, usually
`http://localhost:<port>` or a `.tst` name. A device that opens
`http://<this-machine's-address>:<port>` can be redirected to that address,
which it cannot resolve. That is WordPress behavior and is not changed by the
opt-in.

### What `sb status` shows

`sb status` compares what the config asks for with what the running
containers publish (`compose ps`):

- `Ports: local only (127.0.0.1)`: configured for loopback and every running
  port is on a local address.
- `Ports: published on every network interface (exposeToNetwork: true)`:
  the opt-in, and the containers match it.
- `Ports: configured ..., but the running containers still publish db <port>,
  ... on every network interface. Run ./sb up --instance NAME ...`: the
  containers were created before this default or before the setting changed.
- `Ports: not known (...)`: no running container could be read (stopped, or
  Docker unavailable). It never says "local only" without reading them.

`sb status --json` carries `port_exposure`: `configured` (`scope` `loopback`
or `network`, `hosts`), `published` (`scope` `loopback`, `network`, `mixed` or
`unknown`, and each port with its service, host address and host port),
`in_sync` (`true`, `false`, or `null` when unknown) and `next_command`.

### Applying it

The binding is part of the generated Compose file, so it takes effect when
Sandbox (re)creates the containers:

- A new instance gets it when `sb ensure` first boots it.
- An existing instance keeps its current binding until its containers are
  recreated, however long that takes. `sb ensure` on an instance that is
  already up returns it as it is, does not rebind and does not read a changed
  `exposeToNetwork`. `sb up --instance NAME` recreates every service whose
  binding changed (web, database, Mailpit). The named volume `db_data` and the
  `runtime/wp-<instance>` bind mount are kept, so the database and uploads are
  unchanged.
- After adding or removing `exposeToNetwork`, run `sb apply --project-dir DIR`
  to record it and rebind the web tier, then `sb up --instance NAME` to rebind
  the database and Mailpit. `sb apply` recreates only the web tier, by design;
  until `sb up` runs, `sb status` reports the difference.

### IPv6 and the `<domain>:<port>` alternative

Ports are published on IPv4 loopback only. Clients that try every address of
`localhost` (browsers, curl, Python, Node 20 and later) fall back to
`127.0.0.1`, and Node 16 and older try IPv4 first. A client that tries only
`::1` (Node 17 to 19 `http`/`fetch`) gets "connection refused" for
`http://localhost:<port>`; use `http://127.0.0.1:<port>` there.
`[::1]:<port>` is no longer held by the
instance, so another program can listen on it.

The `http://<domain>:<port>` alternative that `sb ensure` names when the
clean-URL proxy is unavailable dials the proxy's address (`127.0.0.77`), where
the instance port is no longer published, so it is no longer offered.

### Remote and hosted sites

A remote host gets the loopback default once its runtime runs this revision
(`sb remote service migrate <remote> --confirm`), and each instance there once
it is recreated (`sb up --instance NAME` on that host, or a deploy that
recreates it). The routes into a remote instance do not use the published
ports from outside the host:

- `sb deploy --expose`, aliases and previews: the remote's Caddy front door
  runs on the host and proxies to `127.0.0.1:<port>`.
- `sb host` targets and stacks: their own generated override already
  publishes the web service on `127.0.0.1`. The ports a target's own Compose
  declares are the project's to choose and are not changed.
- Tailnet names: the remote's nginx listens on the tailnet address and
  proxies to the upstream the name was added with. A `127.0.0.1:<port>`
  upstream keeps working. A name added with the host's own LAN or tailnet
  address and an instance's port stops answering once that instance is
  rebound; point it at loopback with `sb host tailnet-name add FQDN --remote R
  --upstream 127.0.0.1:<port> --replace-upstream`.
- Host ingress adapters (Herd/Valet, system Caddy and others) proxy to
  `127.0.0.1:<port>`.
- The remote's own clean-URL proxy and `sb ci` jobs use `host.docker.internal`
  and follow the Linux rules above.

`exposeToNetwork` is ignored for deployed copies (see above), so a remote
instance cannot be opened to every interface of its host through this key.

## Aliases (extra hostnames)

`aliases` lists additional hostnames one instance answers on, alongside its
primary domain. The CDN case is the motivating one: point a CDN pull zone at
the instance, give it its own hostname, and let it fetch assets without the
origin redirecting it away.

Declaring an alias reaches four places, and it needs all four to actually work:

1. **Route.** The generated Caddyfile gets a site block per alias, reverse-
   proxying the same instance port as the primary domain. Aliases are routed
   even when the instance has no `.tst` domain — the proxy matches on `Host`.
2. **Certificate.** `./sb secure` mints ONE cert per instance, keyed by its
   primary domain, with every alias as an extra SAN. The alias site block reads
   the primary's cert files, so https covers every name at once.
3. **wp-config.** `WP_HOME` and `WP_SITEURL` are defined from the request host
   **when that host is a declared alias**, so WordPress serves the alias as
   itself rather than redirecting to the primary domain.
4. **Instance block.** The declaration is persisted into
   `sandbox.local.yml`, so it survives `sb apply` and travels to a remote with
   the project.

**Resolution is yours to arrange.** Only `.tst` names are wildcarded by the
sandbox resolver; any other alias needs an `/etc/hosts` entry locally, or a
real DNS record for a remote.

### What the host-aware URL does and does not do

The generated PHP matches `$_SERVER['HTTP_HOST']` against the declared alias
list and nothing else. Anything unrecognized — a spoofed `Host` header, the
instance's own primary domain, or wp-cli, which sets no `HTTP_HOST` at all —
leaves both constants undefined and WordPress falls back to the `home` and
`siteurl` options exactly as before. That is deliberate:

- It is **additive**. The primary hostname's behavior is unchanged, so adding
  an alias cannot break a working site.
- `HTTP_HOST` is attacker-controlled. Allowlisting it is what stops a forged
  `Host` from rewriting the URL WordPress prints into a password-reset mail.
- A request that arrives with a port in the `Host` (`cdn.example.com:8188`)
  does not match a bare alias, and falls back the same way.

The scheme comes from `X-Forwarded-Proto` when the direct `HTTPS` flag is
absent, because Caddy — and, on a remote, Cloudflare in front of it —
terminates TLS and forwards plain HTTP.

Because the constants outrank the DB options whenever they ARE defined,
`wp option update home` only ever affects the primary hostname. That is the
same relationship any `WP_HOME` constant has with the option.

### Not available for multisite or herd

Aliases resolve to an empty list on a multisite instance: a network already
maps hostnames to sites through `wp_site.domain`, and a second name for site 1
would fight that mapping rather than extend it. Use subdomain multisite's
wildcard route instead. Herd serves its own sites at `<name>.test` and never
routes through the sandbox proxy, so aliases do not apply there either.

### On a remote

`./sb deploy --expose` routes the primary domain first, then each alias, so a
bad alias never leaves the instance unreachable on its own hostname.
`--alias HOSTNAME` (repeatable) overrides the project declaration for a one-off.

Remote routes are per-hostname files, so changing `--domain` leaves the old
route serving. Deploy reports those as `stale_routes`; `--prune-routes` deletes
the ones that point at this instance's port and are neither the current domain
nor a declared alias. Pruning is opt-in because the inventory is read from the
whole host, and a route may belong to a checkout that this project's config
cannot see.

### `delivery` route contract (Feature 054)

An optional project-level `delivery` object declares the public application
proof required by `deploy --expose` and `preview create`. Route configuration
and verification are separate: a written route is `configured`, never proof
that the public application is ready.

```json
{
  "delivery": {
    "schemaVersion": 1,
    "routes": {
      "deadlineSeconds": 120,
      "aliasPolicy": "serve_or_redirect_to_primary",
      "checks": [
        {"path": "/health", "statuses": [200], "markers": [
          {"kind": "header_equals", "field": "X-Application", "expected": "example-app"}
        ]}
      ],
      "releaseIdentity": {
        "required": true, "path": "/health", "kind": "header",
        "field": "X-Release", "expectedFrom": "application_commit"
      },
      "edgeProof": {"required": false}
    }
  }
}
```

The closed schema permits one to eight checks, one to four markers per check,
one to eight allowed status codes per check, and one to 20 unique hostnames.
Paths are absolute public paths without query, fragment, authority, or
userinfo. Unknown keys, secret-like values, sensitive marker headers, and
oversized contracts fail validation. `aliasPolicy` is
`serve_or_redirect_to_primary` or `serve_only`; HTTP must upgrade to HTTPS.

`deadlineSeconds` defaults to 120 and is limited to 10–300 seconds. The CLI
overrides the frozen value with `--verify-timeout` on `deploy` or `preview
create`. Every requested primary and alias is checked for DNS,
HTTP-to-HTTPS redirect, TLS, path/query preservation, allowed status, and all
declared markers under one aggregate deadline. A generic 200, route reload, or
healthy container cannot satisfy the contract.

WordPress without an explicit contract uses the runtime default: `GET
/wp-json/` returns 200, JSON `/url` equals the primary public origin, and
`/namespaces` contains `wp/v2`. This is application availability proof, not
release proof. Generic Compose projects need an explicit marker contract or
receive `delivery_route_contract_required` before requested exposure effects.

Release identity is optional. If no identity mechanism is declared, the
result records `release_identity_state=unsupported` and scope
`application_availability_only`. If it is required, every applicable host
must match the exact application commit or artifact digest. A Sandbox control
revision is never an application release identity. A required edge proof is
owned by the existing edge service and cannot be disabled here.

Covered Feature 054 operations require the controller capabilities
`delivery_outcomes_v1`, `ordinary_recovery_admission_v1`, and
`instance_creation_receipt_v1`; covered public route verification also requires
`delivery_route_verification_v1` before dependent effects. Record the
application source revision, Sandbox control source/runtime revision, and
installed controller runtime revision independently; a project config or
source checkout does not prove that a registered remote has the required
controller.

## Multisite

Multisite works on the Compose runtime (the default). RexEnv refuses a project
with `multisite` set. `sb ensure` and `sb apply` report it as
`wordpress.multisite`.

With `multisite: true` (or `"subdirectory"` / `"subdomain"`), provisioning
runs `wp core multisite-convert` after the single-site install, then:

- writes a marker file (`runtime/wp-<instance>/.sandbox-multisite`) that gates
  the network constants (`MULTISITE`, `SUBDOMAIN_INSTALL`,
  `DOMAIN_CURRENT_SITE` = the URL's host:port, …) inside
  `WORDPRESS_CONFIG_EXTRA`. The gate keeps the constants off until the network
  tables exist, and brings them back after every container restart. Deleting
  the marker drops the instance back to single-site mode.
- writes the WP network `.htaccess` (apache / litespeed; WordPress itself
  never writes it). nginx carries equivalent always-on rules in
  `config/nginx-sandbox.conf` (inert for single-site instances).

`true` means **subdirectory** — the baseline that works on
`localhost:<port>` with no wildcard DNS; sub-sites land at `/<slug>/`.

`"subdomain"` passes `--subdomains` and sets `SUBDOMAIN_INSTALL`. Sub-site
hosts are now **proxied** when the instance has a `.tst` domain: the generated
Caddyfile emits a wildcard site block `*.<name>.tst` alongside the apex
`<name>.tst` (both reverse-proxy the same instance port), so `sub1.<name>.tst`
serves the right sub-site. dnsmasq already wildcards `.tst`, so resolution needs
no extra step. When you `./sb secure` a subdomain-multisite instance, the cert
is minted with a `*.<name>.tst` SAN in addition to `<name>.tst`, so every
sub-site host is HTTPS-trusted by one cert. (Wildcards directly under `.tst` are
browser-rejected, but `*.<name>.tst` — one level deeper — is a valid SAN.)
Plain `localhost:<port>` subdomain multisite still has no per-sub-site hostname;
assign a `.tst` domain to host sub-sites.

## `.wp-env.json` import mapping

When only a `.wp-env.json` exists, it's mapped onto the native schema:

| `.wp-env.json` | → `sandbox.config` |
|---|---|
| `core` (a `wordpress-X.Y.Z.zip` URL or bare version) | `wpVersion` (branches/other URLs → null = latest) |
| `phpVersion` | `phpVersion` |
| `plugins` | `plugins` |
| `themes` | `themes` |
| `mappings` | `mappings` |
| `config` | `config` |
| `multisite` | `multisite` |
| `port` | `port` |
| `testsPort`, `testsEnvironment`, `autoPort` | **ignored** (single-site model) |

`sandbox init` writes the converted result to `sandbox.config.json` so there's
one native source of truth (with `--force` it regenerates the same native file,
preserving an existing `.yml`).

## In-place reconcile (`sb apply` / `apply_config`)

`./sb apply --project-dir <DIR>` (MCP tool `apply_config`) reconciles a
**running** instance with its current `sandbox.config.*` **without dropping the
database or uploads**. Use it after editing config — toggling a constant
(`WP_DEBUG`, `SCRIPT_DEBUG`), adding a plugin/theme, or enabling
multisite. It:

The CLI shortcut `./sb apply --instance NAME` resolves both the instance's
registered project root and its exact registry label. If that saved target is
unavailable, select it explicitly with `--project-dir <DIR> --label <LABEL>`
by itself; do not combine both selectors.

For a ready Docker instance, `sb ensure` first attests that every required web
plane has exactly the read-only self-bind source set generated from
`defaults.plugins_home` plus that instance's `extra_mounts`. Drift returns
`instance_mount_drift`; unavailable or malformed Docker inspection returns
`instance_mount_state_unavailable`; an identified but stopped container set is
started once with `sb up`, and only a failed start returns
`instance_runtime_stopped`, with the start error and the ensure command to rerun. These refusals happen before writing registry, Compose,
environment, snapshots, or project wiring. Run the explicit
`sb apply --project-dir <DIR>` / `apply_config` reconciliation after the state
is available; Herd has no Docker source-bind attestation.

After mount attestation and canonical HTTP reachability, `sb ensure` also runs
a bounded, read-only `wp core is-installed` gate. A successful result keeps the
ready fast path; only an empty `rc=1` result followed by a successful
`wp db query SELECT 1 --skip-column-names` is treated as uninstalled and falls
through to the existing install path using the current project configuration
and per-call overrides. Any output, malformed result, timeout, transport or
database failure returns `instance_install_state_unavailable` with
`mutated:false`, before port, Compose, registry, or project-wiring writes. A
changed `wpVersion` on an installed site remains apply-only; `ensure` only
warns about drift.

`sb apply` (and `sb ensure`) refuses a change to `server` on an existing instance when
the project declares it (`apply_server_change_refused`). The check runs before any change;
`sb server` takes no project lock, so if one lands during a run, a later refusal says earlier
steps may have changed local state. A `server` in the user-global config is a default for new
instances, not a declaration, though `init --force` writes the effective server into the project
file, which then is one. Switch servers in place with `sb server <name> <server>`, or set
the project's `server` to what the instance runs. Omitting `server` preserves the running web
server rather than reverting to the default.

1. Rewrites the `instances.<name>` block in `sandbox.local.yml` from the
   current project config (constants, multisite flag, version pins, extra
   bind-mounts).
2. Regenerates the compose file and `compose up -d --force-recreate`s only the
   web tier. Constants survive via `WORDPRESS_CONFIG_EXTRA`; the DB volume is
   untouched, so **no data loss**. A `phpVersion` change takes effect here (the
   web image is recreated).

   If reconciliation fails after the web tier is touched, apply restores the
   persisted config and generated Compose artifact, then restores the prior web
   lifecycle state. A web tier that was stopped before apply is stopped again
   without a reachability wait; a tier that was running is recreated and checked
   for reachability. Links that apply changed for local plugins, themes and
   mappings point at their old sources again. Plugin activation, newly installed
   packages and database changes are not undone. The error says
   `rollback=succeeded` only when the links are back and the web services run.
   Otherwise it says `rollback=incomplete` and names what is not restored, for
   example a real folder that apply replaced with a link. A site that did not
   answer before apply is not held against the rollback; the error says that the
   problem is older than this change. If that
   pre-apply state cannot be observed, apply uses the
   existing best-effort running-tier recovery path and reports any rollback
   failure explicitly.

3. Re-syncs plugin/theme symlinks + installs (idempotent). If the recreated web
   tier runs but answers with an error, its reachability is judged after this step,
   because the new links can be what repairs it. If it still fails, the error names
   the kind, class, file and line of the last PHP fatal error in the web log. Its
   text can hold secrets, so it is shown only by the `sb logs` command it names.
4. Runs `wp core multisite-convert` if multisite was **newly** enabled
   (idempotent — skips an already-converted network). Switching an existing
   multisite between subdirectory↔subdomain is **not** applied in place; that
   needs a recreate.
5. **Reconciles WordPress core** against the live `wp core version`:

   | config | live core | apply runs |
   |---|---|---|
   | `wpVersion: "6.8.2"` | `6.8.2` | nothing |
   | `wpVersion: "6.8.2"` | anything else | `wp core update --version=6.8.2 --force` (upgrade **or** downgrade) |
   | no pin | current release | nothing |
   | no pin | older | nothing (preserve the live core) |

   Then `wp core update-db` (`--network` on multisite), so the schema follows
   the files. Container recreates never re-version WordPress — core lives in the
   bind mount — and an unpinned in-place apply deliberately preserves that live
   core. An explicit `wpVersion` is the only apply-time core move. If the core
   command reports an error (including a PHP fatal/critical-error path), apply
   fails instead of returning a ready record and restores the pre-apply
   persisted config, generated Compose artifact, and web-tier lifecycle. The
   database and uploads remain untouched; inspect the bounded WP/runtime error
   and retry after the underlying problem is fixed.
   The result comes back as `wp_core: {from, to, changed}`.

   The web health gate probes the instance's canonical URL directly (without
   following redirects); 2xx–4xx responses count as reachable, while 5xx and
   transport failures retry within the bounded timeout.

Contrast with `recreate_instance` (destroy + re-boot — wipes DB + uploads) and
bare `./sb apply` with no `--project-dir` (the legacy alias for `./sb setup`,
which re-applies the sandbox's own `sandbox.yml`).

## Captured mail (Mailpit)

Every instance runs a Mailpit container (SMTP `1025` internally, web UI on the
instance's `mailpit_port`). A generated mu-plugin
(`runtime/wp-<instance>/wp-content/mu-plugins/00-sandbox-mail.php`) routes **all**
PHP mail there: on `phpmailer_init` it switches PHPMailer to SMTP at
`mailpit:1025`, and via `wp_mail_from` it replaces WordPress's default
`wordpress@localhost` sender (which PHPMailer rejects as an invalid address — no
TLD) with `wordpress@sandbox.test`. The mu-plugin lives in the shared
`runtime/wp-<instance>` bind-mount, so it captures mail from **both** the web
tier and the wp-cli tier (CLI / cron / tests). It is (re)written on every
`sb up` and on `sb install`, so it survives `sb down` / `sb up`. Read captured
mail with the MCP `mail_list` / `mail_get` tools, or the Mailpit web UI.

Without it the official `wordpress` image's `sendmail` is absent, so
`wp_mail()` silently returns `false` and nothing reaches Mailpit.

## Snapshot / restore

`./sb snapshot <name>` exports the DB (`wp db export --add-drop-table`) and
tars uploads. Add `--db-only` to omit uploads; when forcing a DB-only overwrite,
any old uploads archive is removed. `./sb restore <name>` runs **`wp db reset --yes` before the
import**, so DB restore is a true point-in-time replacement: tables created
*after* the snapshot (e.g. multisite sub-site `wp_2_*` tables from an FSI run)
are dropped, not merged. `--add-drop-table` alone only drops tables present in
the dump, so without the pre-reset those newer tables would survive. Uploads in
the snapshot are extracted over existing uploads and files added since are
kept (merge stays the default).

Each newly provisioned Docker instance captures a protected DB-only `@install`
baseline and a full `install-baseline` snapshot after final setup or plugin/theme
wiring. A successful onboarding seed refreshes those restore points to include its fixture.
`./sb snapshots` reports `@install` separately (it is a reset target, not a
normal named snapshot); use `./sb reset --yes` or MCP `wp_reset(confirm=true)`
to restore it. MCP `snapshot(name, db_only=true, project_dir=...)` captures a
named DB-only snapshot.

## Host ingress and clean URLs

Omitting `domains.ingress` selects the default provider, `sandbox-caddy` — Sandbox's own
Docker/Caddy proxy plus Sandbox-owned DNS — on every platform and for every runtime.
Naming any other adapter opts in to host adoption. `./sb domains use <provider>` writes the
machine-local selection and `./sb domains use` reports the active one; switching never
reprovisions and never changes the persisted hostname. `SANDBOX_CLEAN_URL_MODE` overrides
both for one shell. Selecting `disabled` also skips secure-at-create before
any proxy, DNS, certificate, or hostname setup. It retains the per-port URL.
See [the clean-URL default](clean-url-default.md).

Host ingress is separate from the project resolver policy. The committed project pin, when
supported by the project schema, is an intent only; a gitignored machine-local override is
the effective choice when both are present. Pins name an ingress adapter (or `disabled`),
not a process, port, or private product database. An unavailable pin is reported as
`pin_unavailable`; Sandbox does not silently choose another incumbent.

```jsonc
// sandbox.config.json — portable intent
{ "domains": { "ingress": "system-caddy" } }

// sandbox.config.override.json — machine-local preference
{ "domains": { "ingress": "herd-valet" } }
```

Use `./sb domains ingress support --json` to inspect tiers and `detect`, `status`, or `plan`
to inspect listener ownership without mutation. `cleanup` and `reconcile` operate only on
an attributable, unchanged route record for the selected project/label. They retain a
minimal non-secret recovery record on drift or incumbent unavailability.

First route mutation requires interactive consent for the observed incumbent identity. MCP
and other non-TTY calls never prompt: they return `pending_consent` or
`pending_credentials` with a machine-local credential reference only. Do not place password
or token values in either project config, ingress-state JSON, output, or a recovery record.
The detailed listener and adapter rules are in [host-ingress.md](host-ingress.md).

The first enabled mutation candidate is `system-caddy` on Linux for exact HTTP hostnames
only. It requires an existing imported `/etc/caddy/conf.d/*.caddy` surface and the explicit
UID/network-root-scoped helper installation documented there. An HTTPS or wildcard request
returns the per-port fallback; it is never silently downgraded to HTTP.

## WordPress runtime selection

`wordpressRuntime` is separate from the durable-job `runtime` policy below. Omission keeps
the existing Compose backend. A committed project may declare version requirements, but a
native mode becomes active only when the same project has an explicit gitignored machine
override (normally `sandbox.config.override.json`).

```jsonc
// sandbox.config.override.json — machine-local and gitignored
{
  "wordpressRuntime": {
    "mode": "managed-native",          // compose | managed-native | incumbent-native
    "adapter": "ubuntu-nspawn",
    "php": "8.3",
    "database": "mariadb-10.11",
    "webServer": "nginx",              // nginx | apache
    "resources": {
      "cpu_percent": 200,
      "memory_bytes": 2147483648,
      "pids": 512,
      "runtime_seconds": 3600,
      "disk_bytes": 8589934592,
      "inodes": 500000,
      "fds": 4096,
      "connections": 512,
      "io_weight": 100
    },
    "egress": []
  }
}
```

Unknown keys and implicit native adapters are errors. `resources` are hard ceilings, not
hints. Source is read-only by default; no writable host path is inferred. Egress remains
deny-by-default. A scoped grant must name an instance owner, exact public CIDR and TCP ports
or an HTTPS hostname, expiry, and revocation state; unsafe or unproven grants stay closed.

Incumbent adapters use `mode: "incumbent-native"` and require an explicit user database
reference in the operation/local secret configuration. Passwords and tokens must not be
placed in `sandbox.config.json`, runtime ownership state, or committed overrides. Herd,
Valet, and POSIX status truthfully reports shared-host/lower isolation.

### Machine default: Sandbox's RexEnv runtime (`owned-native`)

A machine can name a default WordPress runtime in `$SANDBOX_HOME/sandbox.local.yml`.
The machine's owner adds it by hand; a project checkout never does. The RexEnv
installer (`tools/rexenv-helper/install-sandbox-rexenv.sh --set-default`) only prints
this snippet and the file to put it in; it does not edit `sandbox.local.yml`:

```yaml
defaults:
  wordpressRuntime:
    mode: owned-native   # Sandbox's RexEnv instance (docs/research/rexenv-runtime.md)
    adapter: rexenv
```

Selection, first match wins:

1. the project's gitignored override (`sandbox.config.override.json`);
2. an explicit `"mode": "compose"` in the committed project file: the per-site Docker
   fallback;
3. the runtime an existing instance was created with. A registry entry without a
   recorded runtime is Compose, so a new default never converts an existing instance;
4. the machine default;
5. Compose.

A committed native request that differs from the machine default still needs the
override, as before. `sb status` shows the chosen mode and its `source`
(`machine_override`, `project_requirement`, `persisted`, `machine_default`, `default`).

Without a machine default, `./sb ensure --runtime rexenv` (or `--runtime docker`) is
the explicit choice for a new instance. A project that asks for `owned-native` with no
such choice is refused with `explicit_selection_required` and nothing is created; it
never gets a Docker site instead. An existing instance keeps its runtime: a RexEnv
instance stays RexEnv for later commands without the flag, and an existing Docker
instance is not blocked by the project's request.

The RexEnv backend is `adoptable` (Linux only) on the evidence of the live suite
(`tests/live_rexenv_acceptance.py`, job `d333f849` on xspeed-dev, 2026-12-09: 17 passed;
the no-Docker job and two co-tenant checks were not configured and skipped). Run the
suite with `SANDBOX_LIVE_REXENV=1` as a durable job; its scratch root
(`SANDBOX_LIVE_REXENV_ROOT`, default `<first allowed root>/live-rexenv`) must be inside
the helper's `allowed_roots`, or the run units cannot see the projects and SQL dumps.
It keeps the site binding in the instance's
registry record (`wordpress_runtime`, `rexenv`, including the `docroot`), serves the
site at `http://<instance>.localhost:28088`, and links local plugin paths only: an
active WordPress.org or zip plugin is refused, an inactive one is reported as not
installed, and on-demand catalog entries are left out. A RexEnv outage refuses and never
falls back to Docker; a create that cannot reach RexEnv at all leaves no record behind.
RexEnv creates the site without `--path`, so it installs WordPress and the database into
a docroot it manages (`<RexEnv data>/rexenv/Sites/<site>`, group `sandbox-rex`) and
deletes that docroot with the site. The binding records that docroot only when RexEnv
reports it as managed; Sandbox makes and deletes no docroot of its own and never writes
into `runtime/wp-<instance>`. A site RexEnv does not manage (one made with `--path`) is
refused with `site_docroot_missing` and can still be deleted. WP-CLI, `exec` and the
data commands run on RexEnv's own PHP build for the site's version (the host's PHP may
lack `mysqli`). A plugin path must be under the helper's allowed roots, or the run unit
cannot see it. `compose()` refuses an instance recorded as `owned_native`, and so do the
paths that build a Docker site directly (`sb init`, `sb plugin-check`, the CI fan-out).
`sb status` and `sb instance delete` act on the recorded instance even after the project
file changes or its directory is gone. `sb wp`, `snapshot`, `restore`, `reset`, `exec`
and `status` work on a RexEnv instance; other WordPress commands refuse.

Mode/adapter changes are refused once an instance contains data. Export/recreate/import is a
separate future workflow; ordinary `ensure` and `apply` never migrate between runtimes.
Use `./sb native support --json` and `./sb native preflight --project-dir . --json` before
selection. Use `./sb native credential-status --json` to inspect the separate
managed Credential Vault declaration and status-only binding projection. It is
read-only and remains blocked while support is `implemented_unproven` or
`adoptable` is false. No credential value, source content, lease, or
authorization header is accepted or returned by this command. See
[native-runtime-isolation.md](native-runtime-isolation.md) and
[credential-vault.md](credential-vault.md).

## Where it's consumed

- `ensure_instance(project_dir)` / `sandbox init` / `sandbox ensure` — boot the
  instance using `plugins`/`mappings`/`server`/version pins/`config`.
- `apply_config(project_dir)` / `sandbox apply --project-dir` — reconcile a
  running instance with its config in place (no data loss).
- `run_tests(project_dir)` / `sandbox test` — provision the external WP harness
  at `wpVersion` and run phpunit in the wp-cli container at `phpVersion`.
- `focus_get(project_dir)` — returns the project's plugin + its `CLAUDE.md`.

Machine/global defaults (ports base, admin creds, image defaults) live in
`sandbox.yml`; per-machine overrides in the gitignored `sandbox.local.yml`.

### Machine-local remote metadata

Each `remotes:` entry in `sandbox.local.yml` may include an optional lowercase
`provider` slug:

```yaml
remotes:
  myvps:
    provider: hetzner
```

This field is descriptive only. `sb remote list` displays the configured value, or
`unknown` when it is absent; it does not infer provider behavior, billing, or transport.
Because it is machine-local metadata, edit `provider` directly in `sandbox.local.yml`
when needed.

## Durable runtime policy

`runtime` is an optional project-level policy for explicit argv development and
test jobs. Without it Sandbox preserves local behavior. With a configured
provisioned remote, it can make remote execution the project default:

```jsonc
{
  "runtime": {
    "default": "remote",                 // local | remote
    "remote": "scaleway-sandbox",        // required for default remote
    "workspace": "default",              // reusable label
    "executionProfile": "unit",
    "outputProfile": "smart",
    "maxParallel": 4,
    "retentionDays": 7,
    "executionProfiles": {
      "e2e-long": {"timeoutSeconds": 21600, "stallSeconds": 900,
                    "cancelGraceSeconds": 60, "cleanup": "retain"}
    },
    "outputProfiles": {
      "sample-20": {"mode": "sampled", "everyLines": 20,
                    "heartbeatSeconds": 30}
    }
  }
}
```

For example, `./sb job-start --profile unit -- <argv>` selects the built-in
`unit` execution deadline profile for an explicit job.

Execution policy resolves in this order: explicit job fields, selected workspace
policy, project runtime policy, then the operation fallback (`exec`). `None` is
the only absence sentinel, so `--no-cancel-on-stall` is an explicit false
override rather than an instruction to inherit a profile's true value. A
workspace may choose an execution/output profile:

```jsonc
"workspaces": {
  "qa": {"executionProfile": "e2e-long", "outputProfile": "sample-20"}
}
```

Every profile has a finite timeout (at most seven days). Built-ins are `exec`,
`unit`, `integration`, `e2e`, `ci`, `overall`, and `overnight`; output built-ins
are `full`, `smart`, `errors`, `sampled`, and `quiet`. Explicit `--timeout`
overrides a profile. `--local` overrides a configured remote; `--remote NAME`
selects a named provisioned remote.

Accepted jobs retain the resolved profile, deadline source/reminder, stall
threshold, cancellation grace, cancel-on-stall value, cleanup policy, and field
provenance. Remote submission sends that frozen policy and requires
`job.execution-policy.v1` before staging; an older or unadvertised controller is
refused with reprovision/update guidance instead of applying its own config.
This source release adds the client check and advertised capability only; it is
not proof that any existing remote controller has been updated or reprovisioned.

Use `sb exec … --detach -- <argv>` for long work, then read `sb job-status` and
`sb job-output`. Output is durably retained on the execution host, not held in
an SSH/MCP child-process pipe. Persistent named workspaces are for development;
use isolated deterministic labels for parallel matrix cells, and reset/destroy
them explicitly when no active lease remains.

Remote CI uses the selected runtime remote when `ci run` omits `--local`. Its
outer deadline belongs to Sandbox, while the remote co-located `act` invocation
executes one workflow cell per durable child. A blocked preflight is a no-side-
effect result; pass each exact compatibility ID with `--accept-difference` only
when the semantic divergence is intentional and reviewable.

On a shared host, cap the container each job runs in with repeatable
`--container-limit KEY=VALUE`: `memory=2g` (memory and swap), `cpus=2`,
`pids=512` and `cgroup-parent=NAME.slice` (a systemd slice that caps every CI
container together). Nothing else about the container can be set this way; an
unknown key, a malformed value or a repeated key stops the run before anything
starts. Each key you leave out gets a default: `memory=3g`, `cpus=2` and, on a
host that installs `/etc/systemd/system/ci.slice`, `cgroup-parent=ci.slice`. A
host without that file gets no parent slice. The defaults are filled in where
`act` runs, so a remote run uses the remote host's slice. `act` runs one job at
a time per host, so a second run waits for the first.

Each cell's `output` in the result is the last 6000 characters of its `act`
stdout and stderr. `--output-limit N` keeps the last N characters instead, and
`--output-limit 0` keeps all of it; a negative value stops the run before
anything starts. A cell that hits `--timeout` keeps the output it wrote before
the deadline. The limit reaches `--async`, every remote durable child and the
MCP `ci_run` tool (`output_limit`). Children get the flag only when it differs
from 6000, so a remote installed before this option accepts default runs.

`--as-runner` runs each workflow job as GitHub's runner user (`runner`, uid
1001, passwordless `sudo`) instead of root, so file permissions behave as on
GitHub: a directory at `0555` blocks writes. It maps `ubuntu-latest` and
`ubuntu-22.04` to `catthehacker/ubuntu:runner-22.04` (the same release the
default map uses for `ubuntu-latest`, not GitHub's current 24.04), and
`ubuntu-20.04` and `ubuntu-24.04` to their `runner-` images. Every job `act` will
run is checked, including the selected jobs' `needs` chain with all its cells. A
`runs-on` with no runner image (Windows, macOS, a self-hosted label, an
expression other than `${{ matrix.KEY }}`) or a reusable-workflow job stops the run
before any secret, instance, `--async` launch or remote submission; it never falls
back to root. A job-level `container:`, service containers and Docker actions keep
their own image's user, as on GitHub. Without the option the `act-` images, as
root, are used as before. It combines with `--container-limit` and is forwarded to
every remote durable child and to `--async`; the MCP `ci_run` tool does not take
it. The job's tool cache (`RUNNER_TOOL_CACHE` and `AGENT_TOOLSDIRECTORY`) is
`/home/runner/hostedtoolcache` in the job container, so `actions/setup-node`,
`setup-python` and `shivammathur/setup-php` add versions as `runner` (each checked
on xspeed-dev with a version not yet cached). act's shared
`act-toolcache` volume at `/opt/hostedtoolcache` holds root-owned folders from
root jobs, so `runner` cannot write it. The cache is gone with the container;
each run downloads what it installs, as on a fresh GitHub runner. act still
reports `${{ runner.tool_cache }}` as `/opt/hostedtoolcache`, so a step that
builds a path from it misses these tools; use `$RUNNER_TOOL_CACHE`. The variables
reach every job act runs, a job-level `container:` included, where an image
without `runner` gets the folder created by its own user. Under act,
`shivammathur/setup-php` treats the job as self-hosted and sets
`RUNNER_TOOL_CACHE=/opt/hostedtoolcache` for the steps after it, so a setup action
later in the same job that installs an uncached version fails with `EACCES`
again; run those setup actions before `setup-php`. A named job with that
order also keeps the CI lock (see "CI jobs side by side").

The checkout is bind-mounted into the job container, so `runner` (uid 1001) must
be able to write it: true where the host user that owns the workspace is uid 1001
(xspeed-dev); elsewhere a workflow that writes to its workspace fails with
permission errors. Pull the image on the host that runs `act` before the first
run (`docker pull catthehacker/ubuntu:runner-22.04`, about 2.2 GB): `act` pulls a
missing image itself, inside the cell's timeout and while other runs wait for it.

A caller that mints a credential for one run, such as a short-lived GitHub
token, passes it with `--secrets-stdin` (local runs only, not with `--async`):
`NAME=value` lines on stdin, one printable word per value. They override
`sandbox.local.yml`, need no allowlist entry, and all reach `act`, so
`GITHUB_TOKEN` there is what `${{ github.token }}` reads. A run reads every
`secrets.NAME` inside any `${{ }}`, also in a compound expression such as
`${{ secrets.X || github.token }}`, and refuses one with no value before
anything starts.
A step whose condition is exactly `${{ !env.ACT }}` is one act leaves out, so
its secrets are not asked for.

## Hermes remote defaults

`sb hermes` stores no provider credentials in project configuration. It uses an
explicit configured `remote` from the existing `sandbox.local.yml` `remotes:`
mapping, and creates remote runtime metadata at
`$SANDBOX_HOME/runtime/hermes.json`. The remote account owns Hermes under
`$HOME/.hermes` and managed Git checkouts under
`$SANDBOX_HOME/hermes-repos`.

The generated profile runs the absolute remote `sb mcp` command with the same
`SANDBOX_HOME`, keeps MCP calls sequential, enables the complete Sandbox MCP
catalog, and uses manual terminal approval with dangerous cron commands denied.
See [hermes-agent.md](hermes-agent.md) for the operator workflow and trust
boundary.

## Instance-scoped server configuration fragments

Sandbox provides safe, validated, instance-scoped web server configuration fragments
through the `sb server config` command family. This enables page caching, custom rewrite
rules, and header manipulation without modifying global server templates, container
mounts, or shared host infrastructure.

### Supported web servers

- `nginx`: Supported via isolated container syntax validation (`nginx -t`) and graceful reload.
- `litespeed` (OpenLiteSpeed): Supported via isolated exact-image container syntax check and graceful restart.
- `apache`, `herd`: Explicitly unsupported. Any mutation attempt on an instance using Apache or Herd is refused with `server_unsupported` without modifying runtime or disk state.

### Commands

- `sb server config apply --name <NAME> (--file <PATH> | --stdin) [--authority <AUTH>] [--json]`
  Validates, activates, and reloads the server configuration with the supplied fragment.
  If the fragment is identical to the current active fragment, it returns `no_op` without reloading.
- `sb server config list [--json]`
  Lists active server configuration fragments and their metadata (name, authority, size, digest).
- `sb server config show <NAME> [--content | --output <PATH>] [--json]`
  Shows fragment metadata. With `--content`, writes raw exact fragment bytes directly to stdout buffer (incompatible with `--json`). With `--output <PATH>`, exports raw bytes to an owner-only (0600) regular file with safe parent directory validation.
- `sb server config revert --name <NAME> [--json]`
  Reverts and removes the named fragment, validates the remaining configuration, and reloads the server.

### Cache status header

Sandbox refuses response-header directives by default. To allow a cache status
header, set one name in the operator's `$SANDBOX_HOME/sandbox.local.yml` on the
machine that runs the instance:

```yaml
server_config:
  cache_status_header: X-Example-Cache
```

The name must be an ASCII `X-<name>-Cache` header, up to 62 characters.
Sandbox matches it without regard to case. The existing context, directive
and value checks still apply to nginx `add_header` and OpenLiteSpeed
`header set`. Project configuration cannot grant this permission. Until the
header is set, new or changed fragments that use it are refused. Existing
active fragments keep working. A malformed machine setting refuses server
config commands with `server_config_policy_invalid`.

### Plugin rules authority (nginx)

`wordpress-cache-v1` admits only a small cache shape. A plugin's exact nginx
output (xSpeed's unified block, for example) usually needs more: variables
built from request headers, `if` tests on `$http_*` values, rewrite targets
that contain variables, more than one response header, gzip settings and a hit
log. `wordpress-plugin-rules-v1` admits that shape on nginx only, so the rules a
plugin generates can be tested unchanged on a Sandbox WordPress stack.

The operator grants it per machine in `$SANDBOX_HOME/sandbox.local.yml`;
project configuration cannot grant it:

```yaml
server_config:
  authorities: [wordpress-plugin-rules-v1]
```

Then apply the fragment with the authority named:

```bash
./sb server config apply --name xspeed --file xspeed-nginx.conf --authority wordpress-plugin-rules-v1
```

Without the grant the apply is refused with `authority_not_enabled`; on
OpenLiteSpeed it is refused with `server_unsupported`. An unknown name in
`server_config.authorities` refuses server config commands with
`server_config_policy_invalid`. Removing the grant refuses new or changed
fragments of that authority; active ones keep working until reverted.

What the authority admits, all at server level or one block deep:

- `set $name value;` and `if (<test>) { set ...; rewrite ...; break; }`. A test
  is a variable, a comparison (`=`, `!=`, `~`, `~*`, `!~`, `!~*`) of a variable,
  or a file test (`-f`, `-e`, `-d`, negated or not) on
  `$document_root/wp-content/cache/...` or `.../wp-content/uploads/...`.
- `rewrite <regex> <target> last|break;` with a target under
  `/wp-content/cache/` or `/wp-content/uploads/` ending in `.html`, `.webp`,
  or `.avif`. The path can contain variables. For image negotiation, nginx
  can test for a WebP or AVIF sibling of the request URI and append that
  suffix to a JPEG or PNG request.
- An `internal` prefix location at `location ^~ /wp-content/cache/<directory>/` and
  `location ~|~* \.(ext|ext)$` for file extensions other than PHP ones. Inside:
  `internal`, `expires`, `etag`, `add_header` with a literal value (no
  variables; `Set-Cookie`, `Location`, `Content-Type`, `X-Sandbox-*`,
  `X-Forwarded-*` and credential-like names are refused) and
  `access_log off` or `access_log /var/www/html/wp-content/uploads/<path>.log
  [combined] [buffer=N] [flush=T]`. nginx blocks HTTP access to uploads
  paths ending in `.log`.
- The `gzip` directives at server level (they override the site's http-level
  gzip).

Proxying, `include`, `return`, `root`, `listen`, FastCGI, server-level
`add_header`, URLs and the login, admin, REST and Sandbox paths stay refused.
The nginx service mounts the docroot read-only with a writable
`wp-content/uploads` mount for hit logs. Create the log's parent directory
before applying the fragment. For an existing nginx instance, run
`./sb apply --project-dir <DIR>` to reconcile the writable mount first.
The isolated `nginx -t` check mounts an empty scratch tree for uploads.

### Bounds and input validation

- **Size bounds**: 1 to 262,144 bytes (256 KB). Empty input and oversized files are refused.
- **Naming**: 1 to 64 lowercase alphanumeric characters, dashes, and underscores (`^[a-z0-9-_]{1,64}$`).
- **Forbidden directives**: Refuses global listener, SSL, upstream, resolver, module, and admin directives.
- **Refusal codes**: An authority refusal names its reason (`authority_forbidden`, `authority_scope_forbidden`, `authority_path_forbidden`, `authority_directive_unknown`, `authority_syntax_invalid`, `authority_header_forbidden`, `authority_not_enabled`, `authority_unsupported`, `server_unsupported`). `policy_rejected` is left for adapter checks such as duplicate locations or non-UTF-8 input. A refused `sb server config apply --json` sets `error_code` to that reason, plus a `hint` where one exists.
- **Image negotiation is outside the cache authority**: `wordpress-cache-v1` allows file tests and rewrite targets only under `wp-content/cache`. A WebP/AVIF `Accept` rewrite to `wp-content/uploads` siblings is refused with `authority_path_forbidden`. On nginx, `wordpress-plugin-rules-v1` admits it once the operator grants that authority; the cache authority is not widened for it.
- **Secret detection**: Refuses payloads matching high-confidence credential or secret token patterns.
- **Safe source checks**: Refuses device files (`/dev/null`, `/dev/zero`), FIFOs, symlinks, directories, and mid-read mutated files.

### Transaction phases and terminal outcomes

Mutations proceed through ordered transaction phases:
1. `requested`: Payload received, bounds validated, lock acquired.
2. `prepared`: Generation rendered and published to staging directory.
3. `validated`: Syntax and policy validated inside isolated exact-image container (`--network none`, read-only root).
4. `activating`: Staged configuration promoted to instance runtime mount.
5. `reloading`: Web server gracefully reloaded.
6. `observing_ready`: Container readiness and effective vhost verified.
7. `committed`: State record updated with new generation.

Terminal outcomes:
- `active`: Configuration successfully applied and verified.
- `no_op`: Fragment already active with identical content digest; zero runtime mutation.
- `refused`: Validation failed, unsafe input rejected, or instance not ready; zero runtime mutation.
- `rolled_back`: Post-validation activation/reload failure triggered automatic restoration of prior generation.
- `recovery_needed`: Rollback failed or state journal is corrupted; requires manual inspection and recovery.
- `conflict`: Another mutation holds the instance lock or deadline exceeded.

### Lifecycle gates and isolation

- **Incarnation binding**: Fragments are bound to the instance's unique incarnation ID. Recreating an instance generates a new incarnation; old fragments are disassociated.
- **Server switch gate**: Changing an instance's web server (`sb switch`) is refused if active fragments, unresolved transactions, or recovery-needed states exist. Revert all fragments first.
- **Deletion gate**: Deleting an instance with active fragments requires explicit confirmation (`--confirm-server-config` / confirmation prompt).
- **Restart preservation**: Committed fragments persist across ordinary `sb stop` and `sb start`. On restart, the committed generation is verified and readiness observed before reporting ready.
- **Legacy mount remedy**: Instances created prior to Feature 053 with unattached fragment mounts refuse mutations with `mount_unattached`. Upgrade the instance by running `sb apply-config` or recreating the instance.
