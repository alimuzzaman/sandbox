# Sandbox

A real WordPress environment for plugin designers, developers, and QA teams,
drivable by Claude Code (or any MCP client: Cursor, Cline, Continue, Zed).

## Scoped recovery

Recovery is profile-driven through `sb recovery`. Capture, restore apply, retention deletion,
and schedule activation are protected; see [docs/recovery.md](docs/recovery.md).
For server-first capture, `capture` and `status` work without Drive or a passphrase; `promote`
publishes a retained capture through the encrypted Drive path. Remote retention is read-only until
an eligible capture is retired with `--confirm`.
Read-only PostgreSQL restore inspection reports a bounded phase, refusal code,
request correlation, and local and installed runtime revisions; see
[hosted data recovery](docs/hosted-data-recovery.md).

CLI progress output masks values attached to password, token, secret, and credential
arguments while keeping the command shape visible.

Hosted stack pages and their direct shared services use one stack-scoped link.
Controller issuance requires current applied opt-in and running gate bindings under
physical apply ownership. Uncertain original operations remain fenced; legacy revoke
bits do not prove completion. See [stack access and recovery](docs/login-service.md#the-stack-page).

## Extension boundaries

Sandbox keeps public CLI and MCP behavior stable while feature ownership is modularized:

- project descriptors select `kind` before runtime-specific defaults; omitted `kind` remains `wordpress`;
- registry identity and atomic persistence live behind the project-registry repository;
- runtime capabilities reject unsupported work before process, network, proxy, or registry side effects;
- CLI commands and MCP tool groups are owned by explicit deterministic manifests;
- shared process, HTTP, port, path, and proxy services own mechanisms, while adapters own runtime policy;
- Hermes state, routing, jobs, gateway, and backup planning are bounded modules.

`sandbox_core.py`, `sandbox.registry.COMMANDS`, `sandbox.hermes.facade`, and the MCP
`app.py` helper namespace are compatibility/rollback paths, not extension points.
New code must use the bounded service or registration contract. Their consumer sets
are frozen by architecture tests; removal requires parity evidence and separate
human approval.

## WordPress runtime selection

Compose remains the only automatic/default WordPress runtime. A gitignored machine override
may explicitly select a supported native adapter; detection never opts a project in. Managed
Ubuntu execution is advertised only after effective namespace, mount, network, credential,
resource, and hostile-path proofs pass. Herd, Valet, and declared POSIX profiles are labeled
`trusted_shared_host` and are intended only for trusted project code.

> **Compose trust boundary:** Use Compose only with trusted project, plugin, and
> agent-generated code. Docker containers and workspaces share the host kernel and Docker
> daemon; this is not a hostile-code or multi-tenant security boundary. No per-instance
> deny-by-default egress policy exists.

Inspect support without mutation:

```bash
./sb native support --json
./sb native preflight --project-dir . --json
./sb native install-plan --project-dir . --web-server nginx --json
```

Native package installation is interactive-only. Instance plugins, CLI, tests, Composer, and
jobs never fall back to host execution when managed-native isolation is selected. See
[`docs/native-runtime-isolation.md`](docs/native-runtime-isolation.md) for guarantees,
limitations, egress grants, evidence, and recovery.

**CLI-first, per-project, and MCP-optional.** Each plugin repo carries its own
`sandbox.config.json`. You `cd` into a plugin, and a single MCP server boots a
WordPress instance for that directory on demand and runs the plugin's **real
phpunit tests** — no central catalog, nothing to pre-register.

---

## Get started

The [delivery repair implementation](docs/delivery-repair-implementation.md) tracks
the current instance, initializer, job-control and backup-freshness corrections and
their actual command acceptance. A ready result requires the declared service to
be usable; accepted jobs and configured routes remain distinct from completion.

> **Note:** This is a major rewrite to the per-project model hosted at
> [`alimuzzaman/sandbox`](https://github.com/alimuzzaman/sandbox). Install:

**Prerequisites:** A running Docker-compatible engine (Docker Desktop or
OrbStack on macOS) · Python 3.9+ · Claude Code (or any MCP client). On a fresh
machine, run the OS bootstrap script first:

```bash
# macOS
bash scripts/install-macos.sh   # Homebrew → python3 → Docker Desktop/OrbStack → Reader.md

# Ubuntu / Debian
bash scripts/install-ubuntu.sh  # apt (python3+venv) → Docker CE

# Arch Linux (and derivatives: Manjaro, EndeavourOS)
bash scripts/install-arch.sh    # pacman → python → docker + docker-compose
```

Other Linux distros (Fedora/RHEL, openSUSE, etc.) work too — `./sb setup`
detects `dnf`/`zypper` and offers the right install commands automatically;
there's just no dedicated one-shot bootstrap script for them yet. **Windows**
isn't supported natively (the CLI is a POSIX shell + Python tool, and relies
on Docker Unix sockets and process groups/signals) — run it inside **WSL2**
instead, where it behaves exactly like the Ubuntu path above.

**Clone and set up:**

```bash
git clone -b main https://github.com/alimuzzaman/sandbox.git
cd sandbox
./sb global           # puts `sb` on your PATH (do this first)
./sb --version        # report the checked-in CLI version without setup/mutation
./sb setup            # prepares the CLI and local runtime
./sb guide            # show the runtime-aware CLI catalog
./sb domains setup    # optional: clean no-port URLs → https://<name>.<tld>
```

`setup` offers to install missing prerequisites (default always **No**)
and never needs `sudo` for the base install.

**Remote-only (no local Docker):** a controller that only runs jobs and hosts
stacks on remote servers needs no container engine. Declare it once in
`$SANDBOX_HOME/sandbox.local.yml`:

```yaml
controller:
  local_runtime: none   # docker (default) | none
```

Remote commands never need local Docker either way. With the switch, local
Docker instance commands refuse with a clear message, Herd instances keep
working, and `sb doctor` checks only what a remote-only controller uses. See
[remote-only controllers](docs/clean-url-default.md#remote-only-and-docker-less-controllers).

`sb setup` is registry-wide and cannot be targeted with `--instance` or the
routing `--label`. To reconcile an existing named instance, use
`sb apply --instance NAME`; to prepare one project, use the project-scoped
`sb ensure --project-dir DIR`.

`sb ensure` is project-scoped and refuses `--instance NAME`, which the shared
parser cannot otherwise use safely. Select the project with `--project-dir`
and, when it owns more than one instance, `--label LABEL` (add `--create` when
minting that label). Reconcile an existing named instance with
`sb apply --instance NAME`. When NAME is registered, the refusal prints the
exact `sb ensure --project-dir ROOT [--label LABEL]` command for it.

`sb init` follows the same project-scoped boundary and refuses `--instance
NAME`; pass `--project-dir DIR` so an initializer cannot mutate the tooling
checkout by mistake. For an additional labeled instance, run
`sb ensure --project-dir DIR --label LABEL --create` explicitly.
Init treats that exact directory (or the exact current directory when omitted) as its
maximum root, does not inherit ancestor project markers, and refuses the user home itself.

`sb apply --instance NAME` uses that instance's registered project root and
label together, so a project with several instances cannot redirect the apply
to its default instance. If the saved target cannot be resolved, pass the exact
`--project-dir DIR --label LABEL` pair; do not combine that pair with
`--instance`.

On macOS, the bootstrap also installs [Reader.md](https://github.com/jnahian/reader.md)
by default when Homebrew is available. It provides the `reader` command for
opening local Sandbox documentation and read-only remote documentation folders.
Set `SANDBOX_SKIP_READER_MD=1` before running the bootstrap to opt out; a
Reader.md failure only warns and never prevents Sandbox setup.

Reader.md is maintained in its own Homebrew tap. The bootstrap scopes
Homebrew's required trust grant to its `reader-md` cask before installation;
review that upstream tap if your environment disallows third-party casks.

### Reader.md for agents and operators

Reader.md is an optional **local, visual reading surface**. An agent on the
macOS workstation may open a known local Markdown file or folder when that
helps the operator review documentation:

```bash
reader /absolute/path/to/spec.md
reader /absolute/path/to/folder
```

It is not an MCP server and its window is not evidence an agent can inspect.
Use `fs_read`, repository reads, or `ssh` for machine-readable evidence and
tests. Do not use `reader remote` or `reader rm` from an agent: the former
adds an SSH-backed application connection and the latter removes saved Reader
configuration. Those remain explicit operator commands. `reader ls` is safe
for an operator to inspect configured Reader roots.

New projects whose hostname is omitted use the standards-reserved **`.test`**
suffix. Existing persisted names—including `.tst`—are preserved. Use
`./sb domains status --project-dir . --json` to see the requested name, source,
active resolver, actual and expected address, ownership, health, and fallback.
Sandbox never creates a local override for a public FQDN or a new `.local` name.

A project can pin its own TLD with `"tld": "<your-tld>"` in its
`sandbox.config.json` (overrides the prompt for that project):

```jsonc
// sandbox.config.json
{ "domains": { "tld": "test", "strategy": "systemd-resolved" } }
```

`domains setup` is optional — without it, instances still work at
`http://localhost:<port>`.

Running `./sb global` first means the MCP registration uses `sb` (PATH-based,
like `@wordpress/env`) rather than a hardcoded absolute path — so the
registration survives the repo being moved or re-cloned.

`setup` registers **one** MCP server named `sandbox` at user scope so
**every** `claude` session on the machine has it — from any directory:

```bash
claude          # in any project, in any dir
```

That single server routes by the `project_dir` every tool receives — there are
no per-instance servers to manage.

---

## The per-project model

A plugin repo carries a **`sandbox.config.json`** describing its stack:

```jsonc
{
  "plugins":   ["."],                 // this repo; sibling slugs/paths/zip-URLs for addons
  "mappings":  { "wp-content/plugins/elementor-pro": "/abs/path" },
  "phpVersion": null,                 // null → wordpress:latest; e.g. "8.1"
  "wpVersion":  null,                 // EXACT pin ("6.4" = 6.4.0, not 6.4.x).
                                      // Leave null unless one build is required.
  "server":     "apache",             // apache | nginx | litespeed
  "config":     { "WP_DEBUG": true }, // → wp-config constants
  "tests":      { "suite": "auto" }   // auto-detect WP_UnitTestCase vs Brain/Monkey
}
```

Declared local sources are mounted read-only. When a plugin source has an
existing `vendor/` symlink whose target is outside the current mounts, Sandbox
adds that target as a read-only bind so Composer autoloading works in the
container.

(An existing **`.wp-env.json`** is read as a fallback and converted on
`sandbox init`. Full schema: [`docs/sandbox-config-reference.md`](docs/sandbox-config-reference.md).)

Generic PHP, JavaScript/Node, Docker, Laravel/Sail, Astro, and similar projects
can use the same framework-neutral Compose runtime by declaring `kind: compose`
and their public service in `sandbox.config.json`. See the
[generic Compose configuration reference](docs/sandbox-config-reference.md#generic-compose-projects).

Then, from the plugin directory:

```bash
cd ~/dev/embedpress
sandbox init      # scaffold sandbox.config.json (or convert .wp-env.json),
                  #   boot a per-directory instance, provision the test harness
sandbox test      # auto-select unit or integration mode and run PHPUnit
sandbox test unit       # pure PHPUnit; skips WP suite, polyfills, and test DB
sandbox test integration # externally-provisioned WP suite + isolated test DB
sandbox ensure    # just boot/refresh this project's instance (create-if-missing)
```

`init` is the one command from a bare checkout to a running, testable stack.
Each project gets **one instance by default**, keyed by its directory and
tracked in an on-disk registry. Sibling plugins listed in one config share
that instance. A project can also own additional labelled instances side by
side (e.g. to test a second PHP/WP version, or a zip install alongside dev) —
pass `--label <name>` / `label=` (default `default`); see
`docs/multi-instance-spec.md`.

**With Claude, you don't even run those** — the MCP tools take `project_dir`
(the agent passes your plugin dir), and `ensure_instance` boots on demand. Just
work in the plugin and ask Claude to test/fix/build.

### The test harness (the core value)

Sandbox provides the WP test suite, phpunit, the Yoast polyfills, composer, and
an isolated `wp_tests` database **externally** for integration tests — mounted
only at test time — so a plugin's `composer.json` stays clean. `sandbox test`
resolves `tests.suite` (`auto`, `unit`, or `integration`); auto selects unit only
for unambiguous Brain/Monkey-only evidence and conservatively selects integration
otherwise. Unit mode uses project Composer dependencies and PHPUnit without the WP
suite, polyfills, test DB, or `WP_TESTS_*` environment. The `run_tests` MCP tool
accepts the same optional `mode` and returns the resolved mode with its summary.

Version pins resolve server-aware: `phpVersion: "8.1"` boots `wordpress:php8.1`
on apache, the `-fpm` flavor on nginx, and an OpenLiteSpeed `lsphp81` image on
litespeed; the wp-cli container (where tests run) follows the PHP pin too.

---

## Plain Claude vs. Claude + sandbox

Claude in your IDE is already smart. It can read your code, propose diffs, talk
through architecture. What it **cannot** do alone is run your WordPress, see
what your block actually renders, query your DB, check `debug.log`, or know your
plugin's specific conventions. It's a brilliant pair-programmer working
blindfolded against an unfamiliar codebase. The sandbox removes the blindfold
and hands it the keys.

### What plain Claude has

- Your source code on disk (Read / Write / Edit).
- The internet (web search, fetch).
- Its training knowledge of WordPress / PHP / JS.
- Nothing about *your* WordPress, *your* plugin's conventions, or whether the
  edit it just made actually works.

### What Claude + sandbox has, on top of that

- **A live WordPress** with your plugin symlinked in. Edits land in seconds, no
  rebuild. The agent acts on the stack instead of guessing at it.
- **Real tests on demand** — `run_tests` runs the plugin's phpunit suite against
  an externally-provisioned WP test harness, so "it works" is backed by a green
  run, not a `php -l`.
- **Your plugin's institutional knowledge** auto-loaded. The project's
  `CLAUDE.md` (textdomain rules, `save()` BC traps, build conventions,
  task-tracker board, sister-repo location) reaches the model via `focus_get`.
- **A compact operating prompt** in every Claude session via the MCP
  `instructions` field — reflexes ("first tool call reproduces, not Read"),
  anti-patterns ("declaring fixed from code reading"), the project handshake
  (always pass `project_dir`; call `ensure_instance` first). Deeper guidance
  loads on demand via `load_context` / `load_skill(name)`.
- **Skills + workflows** for the patterns that repeat: `fix` for bugs (one-pass
  loop with paired before/after evidence), `build-feature` for new features
  (three-phase, size-scaled gates), `wp-pilot` for browser-driven admin testing,
  `fluentboards` for task management.

### What that means on three tasks you actually do

**Fix a bug in your plugin.**

| Step | Plain Claude | Claude + sandbox |
|------|--------------|------------------|
| **Understand** | Asks you the version, the active plugins, the theme. | The project's `CLAUDE.md` is already in context; can fetch the task-tracker card via REST in one call. |
| **Reproduce** | "Let me look at the file" → guesses the cause; can't verify. | First tool call provisions whatever the bug needs and triggers it on the live WP; captures the real error as `EVIDENCE.before`. |
| **Find every site** | Reads the file the report names; misses the Pro-side mirror. | Greps every call site across the plugin AND its `-pro` sibling in one pass. |
| **Fix** | Edit, ask you to test, edit again. 3–5 rounds. | Batch-edits every affected file in one pass. |
| **Verify** | "Looks right," or `php -l`. | Re-triggers the failing call → confirms the output flipped → `EVIDENCE.after`. Or `sandbox test` → green. |
| **Ship** | Stops at the working tree. | Commits and pushes verified completed work on the active branch automatically. |

**Build a new feature.** `load_workflow('build-feature')` → Phase 1 ESTABLISH
(verb-led title, size class, live-verifiable success criteria, out-of-scope,
edge cases) → Phase 2 PLAN (reuse audit naming every existing helper/table/route
it'll ride on; cross-surface grep) → Phase 3 BUILD (vertical slices, each
verified by an `sb` CLI/MCP call; non-negotiables — auth, sanitize-in/escape-out, slug
prefixing — enforced per Edit). Final `STATUS: SHIPPED` block pairs every
success criterion with live evidence + rollout notes.

Spec Kit is retired. Routine fixes ship directly on a feature branch with
focused tests and repository gates. Significant architectural, protocol, lock,
or scheduler changes add or update a 1-file decision record in
`docs/decisions/NNNN-<topic>.md` (matched by `paths:` frontmatter; see
`docs/decisions/README.md`) and receive an independent review before merge.
Active multi-phase execution plans live in `docs/plans/`, and `specs/` is
retained as a frozen historical and contract archive.

## Feature specifications index

| # | Feature | Status | Origin |
|---|---------|--------|--------|
| 001 | Per-project-first instance model & modular `sb` | Complete | Internal rewrite |
| 002 | Snapshot & restore from the WP dashboard | Complete | Internal |
| 003 | In-instance WordPress Abilities + MCP Adapter layer | In progress | Novamira parity #1 |
| 004 | Async / background WP-CLI jobs | In progress | Novamira parity #2 |
| 006 | In-product skill authoring (auto-matched playbooks) | Complete | Novamira parity #4 |
| 007 | Headless debugging tools: Query Monitor + dump/dd + Xdebug | Complete | Debugging ask |
| 008 | DB-only snapshots & reset-to-fresh-install (extends 002) | In progress | Snapshot/reset ask |
| 009 | Single Swappable Per-User Base for All Sandbox Machine-State | In progress | Feature ask |
| 010 | Unified Slug-Keyed Plugin Config Map | In progress | Feature ask |
| 013 | First-class WordPress Plugin Check support | In progress | Feature ask |
| 014 | Remote VPS hosting for sandbox instances | In progress | Remote development ask |
| 015 | Managed Hosting with Cloudflare DNS and TLS | In progress | Feature ask |
| 016 | Remote Hermes Agent Integration | In progress | Remote development ask |
| 017 | Hermes State Sync | In progress | Feature ask |
| 018 | Google Drive Full Backup | In progress | Feature ask |
| 019 | Hermes Public Dashboard Access | In progress | Feature ask |
| 020 | Reproducible Hermes Worker Routing | In progress | Feature ask |
| 021 | Generic Project Instances | In progress | Internal rewrite |
| 022 | Sandbox Modular Boundaries | In progress | Feature ask |
| 023 | Scoped Recovery Profiles | In progress | Feature ask |
| 024 | Default Reader.md Bootstrap | In progress | Remote development ask |
| 025 | Reliable Hermes Scheduled Work | In progress | Feature ask |
| 026 | Lenzora TODO Worker | In progress | Feature ask |
| 027 | Hermes Authorization Controls | In progress | Feature ask |
| 028 | Test Execution Modes | In progress | Feature ask |
| 029 | Generic Remote Deploy | In progress | Remote development ask |
| 030 | CLI-first Sandbox operation | In progress | Feature ask |
| 031 | Remote and Hermes Operations Hardening | In progress | Remote development ask |
| 032 | Remote Job Runtime | In progress | Remote development ask |
| 033 | Agent-aware incremental remote sync | In progress | Remote development ask |
| 034 | Google Drive Backups for Permanent Instances | In progress | Feature ask |
| 035 | Resource Monitoring and Safe Cleanup | In progress | Feature ask |
| 036 | Deep Disk Attribution | In progress | Feature ask |
| 037 | Host Ingress Adoption | In progress | Feature ask |
| 038 | TLD and DNS Adoption | In progress | Feature ask |
| 039 | Native Runtime Adoption | In progress | Feature ask |
| 040 | xCloud API Adoption | In progress | Feature ask |
| 041 | Safe Secret Inspection | In progress | Feature ask |
| 042 | Sandbox Config Subdirectory | In progress | Feature ask |
| 042 | One-Click Host Storage Reclamation | In progress | Remote development ask |
| 043 | Scheduled storage-pressure monitor and safe-tier reaper | In progress | Remote development ask |
| 044 | Shared node store and hardlinked git workspaces | In progress | Remote development ask |
| 045 | Managed Credential Vault and Isolation Evidence | In progress | Feature ask |
| 046 | Remote Host Swap and Memory Monitor Commands | In progress | Remote development ask |
| 047 | Host Resource Governance | In progress | Feature ask |
| 048 | Observation-Only Hosting Recovery | In progress | Feature ask |
| 049 | OCI Trust and Verification | In progress | Feature ask |
| 050 | Secure Private Image Staging | In progress | Feature ask |
| 051 | Immutable Activation and Recovery | In progress | Feature ask |
| 052 | Owned Storage Authority | In progress | Remote development ask |
| 053 | Instance-Scoped Server Configuration Fragments | In progress | Feature ask |
| 054 | Recoverable Delivery Outcomes | In progress | Feature ask |

**Verify a UI flow.** `visit` is URL-scoped (WordPress or generic Compose), opens
a real admin or frontend URL, and returns a screenshot, DOM, and console errors
without you switching tabs.

### The two underlying patterns

1. **Live evidence is the only evidence.** Every "fixed" / "shipped" /
   "verified" is backed by an `sb` CLI/MCP call (or a test run) against the running
   WordPress — not a claim from reading code.
2. **Verified changes ship as a normal Git update.** Sandbox commits and pushes
   the active branch after required checks. Force-pushes, tags, releases,
   deployments, and PR actions remain explicit.

---

## CLI-first operation (MCP optional)

### Safe secret inspection and use

Use the registered-source secret broker to list key names or structured key
paths across dotenv, JSON, INI, properties, TOML, YAML, XML, PEM, opaque-token,
binary-container, and opt-in Infisical sources. An Infisical source names one
exact project/environment/path/key, keeps each controller's distinct bootstrap
credential in macOS Keychain or an existing unlocked Linux Secret Service, and
permits exact inspection/validation, a registered fixed child, and explicitly
bound [hosted Compose inputs](docs/remote-hosting.md#infisical-backed-compose-inputs). Tailscale
provides the private route; verified HTTPS and Infisical identity still provide
endpoint authentication and authorization. Sandbox never falls back to a public
endpoint, plaintext credential, shared controller credential, or general vault
browsing. Placing a controller credential approves the canonical project root and endpoint,
exact selector, MCP grants, and every fixed consuming profile as one versioned
authority; changing any of them requires the operator to place the credential
again. New secrets can be saved in Infisical from every device through an owner-registered
[secret store](docs/secret-inspection.md#6e-save-new-secrets-in-a-shared-store): `sb secrets set --store`.
Provider credential reads/status, DNS, and HTTPS work runs in a disposable helper under
one total deadline. Before parsing, `secrets source-info` can report
whether the registered file exists, whether it is empty, its type, a size
bucket, and whether the broker can safely open it—without reading its contents
or returning its path. It can validate or apply a fixed mask to an
eligible scalar, run a bounded trusted child without displaying the credential,
and update one dotenv assignment through protected input. An operator can keep
one child such as a dev server running with its secret for up to 12 hours with
`secrets run --session` in their own foreground terminal; agents stay on the
bounded run. Plaintext reveal is a
human-only local TTY exception and is never available through MCP. See
[Safe secret inspection](docs/secret-inspection.md) or load the
`secret-inspection` skill for the least-disclosure workflow and incident steps.

Optional CLI-only ownership profiles add names-only classification, separately
approved create-only migration, and scoped runs with explicit mapped keys.
Source cleanup requires its own human approval. Storage remains operator-attested;
live provider/controller proofs and human security review are still required
before real migration. See [ownership profiles](docs/secret-inspection.md#ownership-profiles-and-create-only-migration).

### Publishing notes and mockups

`sb notes` publishes markdown or HTML files to an Agent Notes service and
`sb mockups` publishes a folder with an `index.html` as one HTML note with image
assets. `sb notes sync DIR` keeps a folder of markdown files published and can be
rerun. The bearer token is minted once with `sb notes login` and held by the
secrets broker; it is never in argv, output or config. See
[docs/agent-notes.md](docs/agent-notes.md).

### Host storage monitoring and safe cleanup

Inspect local or named-remote storage without booting an instance:

```sh
./sb resources status --json
./sb resources status --remote scaleway-sandbox --thorough --budget 60 --json
./sb resources status --remote scaleway-sandbox --deep --budget 600 --json
# whole-host attribution in one command (rebuilds the cached directory index)
./sb resources status --remote scaleway-sandbox --refresh --json
# always-available: capacity plus the cached index, no disk walk
./sb resources status --remote scaleway-sandbox --fast
./sb resources monitor --remote scaleway-sandbox --scheduled --json
./sb resources schedule --remote scaleway-sandbox --json   # render only
./sb resources plan --scope cache --thorough --budget 60 --json
./sb resources plan --scope stale --thorough --budget 90 --json
```

`resources monitor` performs a bounded cache-only pressure pass (900 seconds
by default) and records the result. `--scheduled` is a trigger label only;
`--dry-run` guarantees that automatic cleanup and reaping do not delete, while
still allowing the local monitor record and review-plan metadata to be written.
The monitor policy is resolved before any host-facing service is built, and
warning/normal runs exit 0 while critical, unknown, refused, or failed runs
exit 1. Automatic reclamation and real reaping are off by default.

`resources schedule` renders a disabled systemd user service/timer on Linux or
a review-only launchd user plist on macOS. Launchd activation is refused because it cannot
enforce the configured timeout. Systemd installs nothing unless the operator passes
`--activate --confirm`; `--deactivate --confirm` removes only the installed receipt-bound
schedule even after policy drift. The unit always runs the fixed cache-only monitor command, and the
rendered plan includes its paths and reverse command. No schedule is activated
by default.

Planning is read-only. Cleanup requires a current target-bound plan plus
`--confirm`, revalidates each exact candidate, and never uses a broad Docker
prune. Cache and stale persistent-resource cleanup are deliberately separate.
Cache scope excludes containers and networks; download cache stays unverified
until positive idle proof exists. Repeat `--resource-id <id>` on a scope plan or
cleanup for an exact subset. Cleanup can stop before the next removal with
`--stop-at-available-bytes <bytes> --capacity-scope-id <id>`; it rechecks that
filesystem's capacity and target identity for every item. Partial cleanup has
`ok=false`, and a partial detached scan exits nonzero. Review the metadata,
redaction, filesystem binding, and evidence limits in
[resource monitoring](docs/resource-monitoring.md#exact-scope-plans-and-incomplete-evidence).
Deep status uses safe mount topology and opaque capacity-scope identities to
measure selected root, Sandbox, Docker, and typed managed filesystems once.
It uses installed `gdu` with allocated-block `du` fallback, deleted-open
allocated-block evidence, and Docker unique/shared/activity/reclaimable
diagnostics without double counting them. It is bounded (budget plus five
seconds), preserves valid partial/cancelled evidence, installs nothing, and
adds no cleanup path.

Deployment storage has its own tiered path. `status` classifies every entry of
`deploy-src` as PROTECTED / LIVE / STOPPED / REGONLY / BASE / ORPHAN with sizes,
mtimes, per-class totals, and index-versus-disk drift; `plan` previews a tier
with a reason per candidate and a skipped list; `cleanup` executes it, writing a
deletion manifest before each removal so "what happened to X" stays answerable:

```sh
./sb resources status  --remote scaleway-sandbox --deep --budget 180
./sb resources plan    --remote scaleway-sandbox --tier safe
./sb resources cleanup --remote scaleway-sandbox --tier safe --confirm
./sb workspace release <checkout-name> --remote scaleway-sandbox    # done with it
./sb workspace ttl <checkout-name> --ttl 14d --remote scaleway-sandbox        # --ttl default undoes either
./sb workspace reap --remote scaleway-sandbox --dry-run
# a deploy-src checkout kept by `workspace destroy` (checkout_retained) or by a
# non-CI job's cleanup (cleanup_state: retained) goes the same way:
# release <checkout-name>, then reap --checkout <checkout-name> --confirm
# keep 30 GiB free for hosted sites: remote test/job submissions that would
# cross it are refused before any upload (remote_storage_floor, spec 066)
./sb remote set-storage-floor scaleway-sandbox --gb 30
# a timed-out source sync left the remote source lock busy: inspect, then release
# it only when its receipt is complete (job-start does this itself for its own)
./sb remote materialization inspect   scaleway-sandbox --project-dir .
./sb remote materialization reconcile scaleway-sandbox --project-dir .
# hosted services that exhausted their on-failure restarts (e.g. after a full
# disk): list, then start them once free space is above the floor
./sb host heal --remote scaleway-sandbox
./sb host heal --remote scaleway-sandbox --confirm
# let the remote reap its own safe tier on a systemd timer (spec 057)
./sb resources routine --remote scaleway-sandbox --enable --confirm --exclude 'lenzora*'
./sb resources routine --remote scaleway-sandbox --status
./sb resources routine --remote scaleway-sandbox --disable --confirm
```

As standalone candidates, only workspace-scoped `node_modules`-style volumes are
eligible — every other volume is protected at every tier, including ones the
engine reports as unused. Reclaiming a workspace (spec 066) removes its whole
`sandbox-<workspace>` Compose project first: every container (also ones that
never bind the checkout, such as a job database), the project's volumes no
other container uses, and its networks; the checkout is deleted only after that
succeeds. Authorized CI job cleanup applies the same stack teardown after its
existing identity checks and before broker source removal. A failed teardown
keeps source and retained cleanup state; workspace reap reports
`stack_teardown_incomplete` and a later run finishes it. A stray container a job started without Compose,
bound only inside the checkout, is planned under `remove_containers` with its evidence and
removed first; any other bound container keeps the workspace (spec 080,
`docs/resource-monitoring.md`). A workspace whose jobs all finished more than 6 hours ago
(`SANDBOX_FINISHED_JOB_IDLE_HOURS` on the host) is a `safe`-tier
`finished_job_idle` candidate even if its stack still runs; a queued or running
job, an unreadable job registry, a live source-family reservation, or an active lease keeps it.
Admission and reclaim share the host reclaim guard; the largest of the three
most recent repository footprints supplies the estimate, or a stated 5 GiB default.
`remote list`, `remote readiness`, and `resources status` show the configured floor. Hosted sites are
untouchable, a partial delete is reported as a
failure rather than success, and the default retention window is 7 days.
`resources routine` installs one `systemd --user` timer on the remote that plans
and executes the same safe-tier selection as `workspace reap` on a cadence
(default `daily`), within the storage monitor's timeout, with
`trigger: "scheduled_routine"` in the manifest. It skips a run while another
reclaim or a hosting apply holds the host, keeps 30 run records for `--status`,
and needs the remote's runtime to match (`sb remote service migrate`).
See [Resource Monitoring and Safe Cleanup](docs/resource-monitoring.md).

### Host swap and memory management

Feature 046 provides remote-only, authenticated host memory and swap operations:

```sh
./sb resources swap-status --remote scaleway-sandbox --json
./sb resources swap-plan --remote scaleway-sandbox --size-gib 4 --json
./sb resources swap-apply --remote scaleway-sandbox --plan-id PLAN_ID --confirm --json
./sb resources swap-disable --remote scaleway-sandbox --confirm --json
./sb resources swap-history --remote scaleway-sandbox --limit 144 --json
```

- **Validation & Refusal**: Planning validates size strictly within `1..8` GiB (`invalid_size`)
  and enforces disk headroom (`headroom_insufficient`).
- **Protected Apply**: Requires `--confirm` (`confirmation_required`) and binds to target identity,
  runtime revision, and observation digest.
- **Replay & Rollback**: Same-identity replays resolve via durable ledger without duplicate mutations;
  mutation failures trigger owned reverse rollback (`rollback_complete` or `rollback_incomplete`).
- **Safe Disable**: Removes owned units/files in reverse order while strictly preserving aggregate
  telemetry history (`/var/log/sandbox/host-memory.jsonl`).
- **Control Plane**: Uses fixed wire actions (`host_memory_*`) through the authenticated control service;
  **never falls back to SSH**.

### Durable remote-first jobs

When `sandbox.config.json` configures a provisioned `runtime.default: "remote"`,
Sandbox recommends remote execution. Local execution remains available only by
an explicit `--local` override. Remote job submission deploys the exact working
tree first, including uncommitted and untracked files; the remote supervisor
persists process output and callers resume it by cursor rather than streaming
child pipes over SSH.

The supervisor tracks the entire launch-owned process group, decoupling job
deadlines from pipe EOF. A child closing its standard streams while running, or
background descendants holding pipes open after the leader exits, cannot bypass
the configured deadline or stall the supervisor. When terminating or cancelling,
the supervisor applies a bounded cancellation grace period and a bounded pipe
drain to preserve final output from short-lived descendants before sealing logs.
If process group cessation cannot be confirmed, the supervisor fails closed: the
job remains in cancelling state and retains its workspace lease to keep durable
exclusion intact. Clearing that uncertainty requires an explicit recovery procedure;
a later status poll does not clear the fence.

`job-output` transfers only bounded pages from those retained logs. Select a
stream, tail, cursor, or bounded long-poll interval (0-20 whole seconds; zero
disables a one-shot wait) to suit the agent's output verbosity; `--follow`
converts a validated zero into its one-second polling wait. The complete sealed
log remains available for later retrieval.

### Recoverable delivery outcomes

Feature 054 requires ordinary `host apply` to run inside a durable local
`job-start` child. The recovery receipt must be committed and read back before
source transfer or other protected effects. A request flag by itself does not
make a direct apply recoverable; legacy direct callers are fenced with a typed
refusal. Use the application checkout and the full absolute Sandbox executable
for both the durable parent and child:

```sh
/absolute/sandbox/sb job-start --local --project-dir /absolute/app \
  --source-commit FULLHEAD --request-id ORIGINAL --timeout 900 -- \
  /absolute/sandbox/sb host apply --project-dir /absolute/app \
  --remote registered-remote --environment staging --confirm --json
```

Inspect the retained job with `job-status`/`job-output`, then use
`./sb delivery inspect` (or MCP `delivery_inspect`) for the joined outcome.
Anything but a complete delivery lists its open checks and one `next_command`.
The default query is recorded-only; `--observe` adds bounded current
read-only evidence. `latest_attempt`, `latest_retained_complete_success`, and
`current_observation` remain separate. For historical results, use the exact
project root and request ID from the original job; sibling checkouts are
different query scopes. `host status` and `host logs` show current state and a
bounded log tail. If an operation selector misses while history has the
attempt, use its retained request ID. See
[`docs/delivery-outcomes.md`](docs/delivery-outcomes.md) for the closed route
contract, exact incarnation/URL receipt rules, permanent guard limits, and
validation status.

The separate `deployment_trace_v1` capability covers the early W11 command
trace. Inspect it with `--trace-id UUID`, or with `--trace-request-id UUID`
when the start acknowledgement is uncertain; add `--mutation-id UUID` only
with a trace ID to resolve one original record. Trace selectors use their own
query mode and do not combine with legacy remote, target, operation, observe,
limit, or cursor selectors. Trace start/record and the owner-status/owner-record
ports are diagnostic writers and readback ports, not job or deployment
authority. Lost acknowledgements use the original selector and ID; an
ambiguous read stops, and no new trace, job, workload request, or initializer
is created. Job evidence reads only the requested rows' pages, including validated
committed WAL pages, without opening SQLite on owner files or changing shared
memory, so a large job history does not make it refuse. The database header is
read before sampling the WAL, so an append meanwhile can enter the captured
head. A checkpoint after that sample, unsupported formats, and oversized
captures remain partial. The
capability and producer wiring passed isolated supported CLI/MCP exercises.
Installed-controller and production verification remain separate gates.

`sb exec` requires a project descriptor (`sandbox.config.json`, `.yml`, or
`.yaml`). A plain directory is refused before source transfer or instance
creation; use `sb job-start` for host commands. Remote exec pushes the checkout's
HEAD plus the deployer's dirty overlay and runs at the checkout root, so before
any transfer it refuses (`exec_descriptor_not_transferred`) a descriptor that
push would not carry. The overlay rule is the deployer's own (regular files
only, no symbolic links); otherwise the descriptor must be in HEAD as a file, or
as a committed relative symlink whose target is carried the same way. A shared
config home under `$SANDBOX_HOME/projects`, an ignored or submodule path, a
project root below the checkout root, and a directory that is not a Git
checkout with a commit are all refused. Keep a committed descriptor in the
checkout root or its `.config/sandbox`.

WordPress projects using Docker run argv in a one-off container of the `wp`
service, in a Compose project of its own, `sandbox-exec-<job id>`. Sandbox
copies the `wp` service from the stack's resolved Compose config (`wp` named
explicitly, so a profiled service counts) into a generated file: no ports,
container name, dependencies, health check or restart policy; argv[0] as
entrypoint; and four labels: `sandbox.job=<job id>`,
`sandbox.job.binding=<nonce>` (one random value per launch),
`sandbox.job.kind=wordpress-exec` and `sandbox.job.registry=<registry id>` (a
random ID stored once in the job registry's own database, so a registry
recreated at the same path gets a new one). The
stack's networks and named volumes are attached as `external`. A `wp` service
that uses `volumes_from` or a `service:`/`container:` network mode is refused
with `wordpress_exec_unsupported_service_shape`, naming the field: Docker
resolves those against other containers, which a one-off copy cannot
reproduce, and no stack Sandbox generates uses them. The stack must be up:
Docker must list every external network and volume, and the stack's own `wp`
container (found by its Compose project and service labels, one-off
containers excluded) must be running, before anything is created and again
right before the command starts. Otherwise the job ends refused with
`wordpress_exec_stack_not_up` and the `sb up` remedy, and a container already
created is removed. Only Docker's own "no such"/"not found" answer counts as
absent; any other probe failure is an engine failure
(`wordpress_exec_launch_refused`). Because the project is separate, the
stack's `up --remove-orphans` never removes an exec container, and an exec
create never removes the stack's orphans: `COMPOSE_REMOVE_ORPHANS` and other
`COMPOSE_*` selectors are cleared for exec calls, and they run with
`--env-file /dev/null` so the project's `.env` cannot set them again. Each
launch resolves its engine once: `DOCKER_HOST` when set, else the endpoint
of the Docker CLI's current context. Every Docker and Compose call of that
launch (preflight, create, the nonce lookup, start, inspect and removal) gets
it as `DOCKER_HOST` with `DOCKER_CONTEXT` unset, so a context switch during
the launch cannot move a step to another engine. A context with TLS material
is pinned by name (`DOCKER_CONTEXT`) instead. The
resolved config already escapes `$`; only argv is escaped, and the file is
read back through `compose config` before anything is created. The read-back
is private: it is parsed and compared in memory without the redaction used
for shown output, and a difference names only the field (entrypoint, command,
environment, working directory, user, network mode, mounts with their access
mode), never its value. A value Compose would interpolate differently is
refused (`wordpress_exec_service_unavailable`). The command's timeout is one
budget that starts before this preflight: every Docker probe, the range lock
wait, the range preparation (its config read and allocation) and the Compose
calls get what is left, with no
minimum, and a step that runs out ends the job `timed_out` before anything is
created. The file holds resolved environment, so it is deleted when the
command ends, or by the supervisor when the job ends if the child was killed
first.

Sandbox creates the container with `docker compose up --no-start --no-deps`,
finds its ID by the nonce label, then runs `docker start -a` and `docker wait`
on that ID, so Docker, not the attach client, reports the exit status. Right
before `docker start`, the child reads the job's lifecycle once from the
registry: a job that is no longer `running` (cancelled, or ended while the
container was created) never starts the command; its container is removed by
nonce and the result is exit 130 with reason `exec_cancelled` or
`exec_interrupted`, naming the lifecycle it saw. A start client that times out
or is cancelled leaves the container to the same removal by nonce (`rm -f`
stops it first) and reports the timeout or cancel. Output
comes from the attached streams: each is capped at 1 MiB and stdout and
stderr stay apart. When the attached client returns while Docker still
reports the container running, the attachment broke: the result is exit 125
with reason `exec_attach_failed` and `output_incomplete`; the same happens
when `docker wait` returns no exit status. A container Docker never started
(its `State.StartedAt` is still zero, as when the attach fails before the
start) did not run the command: the result is exit 125 with reason
`exec_not_started`, never the created container's 0. Output is complete only
when both attached streams reached their end, Docker shows the container
started and exited, `docker wait` returns its code, and the attach client
itself exited with that same code; a client that exited with its own status
is reported `output_incomplete` (reason `exec_output_incomplete`) with the
container's code. A stream that hit its 1 MiB cap is never complete either:
the result carries `stdout_truncated` or `stderr_truncated`. That counts
every pass that bounds the text: the raw capture, UTF-8 decoding, redaction
and the result's own 1 MiB bound. Both flags are kept, one per stream, in the
job's receipt and in its durable result (`result_json`). In each of these
cases the job's output is recorded as `partial`, never as complete. The
container logs with `json-file`, `max-size=1m`, `max-file=1`, so Docker keeps
at most about 1 MiB of it on disk. On a timeout, SIGTERM or SIGINT, Sandbox
stops waiting and keeps the output written so far. A timeout returns exit 124
with reason `exec_timed_out`; a command stopped at the deadline ends the job
`timed_out` with exit code 124 in its durable row (CLI exit 124), whatever
signal ended the child, while an argv that itself exits 124 ends `failed`
with exit 124. Herd instances have no container and are refused. Compose
projects use their declared public service.

WordPress exec always runs as a durable job of its own kind,
`wordpress-exec`: bare `sb exec` waits on one attached, and MCP
`instance_exec` submits one and returns its `job_id` (read it with
`job_status` and `job_output`). The adapter refuses to start a container
anywhere else (`wordpress_exec_requires_job`), including a `runtime-exec` job
from a controller older than this. The command gets the job deadline minus a
20 s cleanup reserve. With `--json`, the top-level `ok` is true only when the
job succeeded with exit code 0; local and remote exec use the same rule, and
so does the shell exit status without `--json`. A remote job's wrapper names
the staged workspace's default instance explicitly (`--project-dir` and
`--label default`, with `SANDBOX_INSTANCE` and `SANDBOX_LABEL` unset), the
same pair its admission locks. The
workspace label stays the lease key. Admission on the execution host also
takes a per-instance lock (`wp-exec-<hash>` of the project root and instance
label), so two exec jobs of one instance queue behind each other whatever
their `--workspace`, and a remote job and host-local exec on the same staged
instance contend for the same lock.

Cleanup is by label. When the command ends (success, failure, timeout or
cancel), the job removes every container carrying its launch's nonce, then
finishes normally and frees its lease; it never waits on Docker to prove
anything. Whatever survives that (a crashed or killed child, a create that
lands after the job ended, a removal that failed) is left to the sweep. A
sweep considers only containers that carry this registry's whole label set
(job, nonce, kind and registry ID) and whose Compose project and service
labels are the job's own (`sandbox-exec-<job id>`, `exec`); any other
container, including one with only the registry label, is ignored. Of those
it removes the ones whose job is no longer running, or is unknown to the
registry, once they are older than the 60-second grace period. The exception
is the supervisor's own job when it ends: its containers are removed at once,
at any age. A removal that fails is retried by the next eligible sweep.

The sweep runs when an exec job's supervisor ends, in `sb
job-reconcile` and MCP `job_reconcile`, and at most once a minute in a
detached process when a controller opens the job services on a host that has
run exec jobs. That startup sweep is claimed under a non-blocking lock on
`exec-sweep.stamp` beside the registry, so one process runs it and status or
cancel never wait for Docker. `sb job-reconcile` runs its own sweep inline
and reports it: `exec_containers_removed` (IDs removed),
`exec_sweep_failures` (each container Docker did not remove, with its error)
and `exec_sweep_error` (why the sweep did not finish). It never removes a
container by name, never touches a running or cancelling job's container,
and never touches another registry's containers. `sb job-cancel` works as
for any job, `--force` included: it marks the job cancelling and signals its
process group.

A container left behind by a crash or a late create is removed by the next
eligible sweep (job end, reconcile or controller startup) once its job is no
longer running and the grace period has passed.

Known limits of WordPress exec:

- A container can keep running after its job has ended, until the next
  sweep: a create that lands late, or a child killed before it removed its
  container. Run `sb job-reconcile` to sweep at once. A terminal exec result
  cannot prove to rendered-source recovery that every Docker consumer stopped.
- Cancellation or stack shutdown can coincide with Docker accepting a start
  request. The same sweep handles a container left by that race.
- The sweep asks the engine the Docker CLI selects at that moment. A
  container created on another engine (the launch's engine, when
  `DOCKER_HOST` or the context changed since) is not seen until a sweep runs
  against that engine.
- The attach client's exit status is the only attach-completion signal the
  Docker CLI gives. An attach error whose status happens to equal the
  command's own exit code cannot be told apart from a clean exit.

Before staging a remote WordPress exec, the controller asks the remote's
installed `sb` for `job.wordpress-exec.v1` through the job transport. It gives
the `sb remote service migrate` remedy only when the remote answers without
the contract; SSH failures and timeouts are reported as transport errors.
Descriptor symlinks may not contain `..`.

Local durable jobs decide host or managed-native once: the job service checks
that decision again when it writes the descriptor and refuses a change
(`execution_runtime_changed`) before anything starts. Managed-native jobs
receive the original argv; Docker-backed jobs re-enter the instance path with
the one instance resolved before submission. On every local path the project is
`--project-dir` or the current directory's project, and `--instance`/`--label`
(or `SANDBOX_INSTANCE`/`SANDBOX_LABEL`, CLI first) must name a record of that
project, or exec refuses with `exec_selector_conflict`. Attached local exec
prints up to 1 MiB of each retained stream on its own stream, says how to resume
the rest, and exits with the child's status (a deadline is 124, a signal N is
128+N). Remote jobs ensure the declared instance before execution.

Generic Compose `exec` success returns stdout bounded to 1 MiB; overflow keeps
both edges around an explicit truncation marker. Failures retain stdout and
stderr independently, each bounded to the 1 MiB process-runner limit; when a
stream overflows, the runner keeps both edges around an explicit truncation
marker. Failures include the child `exit_code`. Human `sb exec` writes those
streams to their matching local streams; `--json` returns one envelope containing
both fields and exits with the child code. A local declared Compose `sb test`
also writes failure stdout and stderr to their matching streams and exits with a
positive child code, or 1 if the code is invalid. A nested remote controller uses
the human path so the outer durable supervisor persists the same separate evidence.

```sh
./sb exec --remote scaleway-sandbox --workspace node-unit --timeout 3600 --detach \
  --request-id node-unit-tests-1 -- npm test
./sb job-status <job-id> --json
./sb job-output <job-id> --follow
./sb job-output <job-id> --stream stderr --tail-bytes 8192 --wait-seconds 2
./sb workspace create --local --workspace node-unit
./sb workspace list --remote scaleway-sandbox --project-identity <id> --json
./sb workspace migrate --remote scaleway-sandbox --project-identity <id> --json
# Apply only the exact unexpired metadata-only plan after reviewing all records:
./sb workspace migrate --remote scaleway-sandbox --plan-id <plan-id> --confirm --json
# Retire exact unattributed legacy records (metadata only; bytes on disk are kept):
./sb workspace retire --remote scaleway-sandbox --legacy-workspace-id <ws_id> [...] --json
./sb workspace retire --remote scaleway-sandbox --plan-id <wr_plan-id> --confirm --json
./sb remote readiness scaleway-sandbox --json              # six readiness rows, each with a remedy (spec 063)
./sb remote network-range propose scaleway-sandbox --json  # read-only: proposes a range and its assign command
./sb remote network-range assign scaleway-sandbox --cidr 10.210.0.0/16 --confirm --json  # no daemon restart
./sb remote docker-pool scaleway-sandbox --json             # read-only plan: hosted targets, other containers, plan_digest
./sb remote docker-pool scaleway-sandbox --confirm --plan-digest <plan_digest> --json   # backup, validate, restart, verify
./sb remote docker-pool scaleway-sandbox --recover-interrupted --expected-running 72 --json # evidence-bound recovery plan
# Plans include measured total/allocated/usable subnet fields; partial IPAM is null, never guessed.
./sb remote domains scaleway-sandbox --json                 # secret-free instance/host route inventory
./sb test matrix --local --workspace node-20 --workspace node-22 --timeout 3600 -- npm test
./sb test matrix --remote scaleway-sandbox --plan verify --timeout 1800 --json
./sb ci run .github/workflows/tests.yml --remote scaleway-sandbox --timeout 3600 --json
./sb job-artifact-get <child-job-id> <artifact-id> --remote scaleway-sandbox \
  --output-file tmp/report.tar
```

Linked Compose worktrees share the primary checkout's remote deploy name
by default. Pin `deploySlug` to keep a legacy worktree deployment. New hosted
Compose networks use assigned development ranges and preserve live network
addresses on reapply. [Deploy names](docs/sandbox-config-reference.md#remote-deploy-path-deployslug) · [Network ranges](docs/remote-hosting.md#development-ranges-spec-063)

Fetch retained binary artifacts with `job-artifact-get --output-file`. Sandbox
checks the file's size and SHA-256 before publishing it, and remote downloads
automatically use pages of at most 512 KiB.

Job ids are never prefix-matched. Every `job-*` command that takes an id requires the
full 16- or 32-character hex id from `job-list`; a shorter value is refused before any
registry or remote call (`invalid_job_id`, `retryable: false`).

Workspace control is backed by an owner-only durable index under
`$SANDBOX_HOME/runtime/workspaces/index.sqlite3`. Remote list/status use project or
workspace identity rather than a deployed checkout path. Legacy `workspace.json`
files remain byte-preserved; ambiguous, malformed, or unattributed records are reported
as `workspace_index_incomplete` instead of an empty inventory. Migration is metadata-only
and never resets/destroys a workspace or removes a Docker network.

Applying a plan adopts every `adoptable` record and succeeds even when other records
stay unresolved; a plan with nothing adoptable is a successful no-op. When records
remain, the result carries `index_complete=false`, `code="workspace_index_incomplete"`,
`unresolved_by_reason` counts, a `message` naming the plan and counts, and a
`next_step` (a `WARNING:`/`next:` pair in text output). A record becomes adoptable only
with exact project-identity evidence (a job record for the same namespace and label);
retrying the apply does not change an unattributed record.

A `workspace.json` the index wrote itself (same workspace id, project identity, label and
path as an index row) is reported as `already_indexed` and does not count as unresolved.
An unresolved record that declares no project identity or workspace id of its own can be
retired: `workspace retire --legacy-workspace-id <id>` (ids as shown by
`workspace migrate --json`) writes an expiring `wr_` plan bound to each record's id, its
`workspace.json` digest and the index generation. `--plan-id <wr_id> --confirm` refuses if
any record changed, disappeared, became attributed, or the generation moved, and otherwise
records the retirement in the index and reports each retired record. Nothing on disk is
deleted or rewritten. A retired record is left out of `workspace list`, migration plans
(shown as `retired`) and the completeness count only while its `workspace.json` bytes are
unchanged; edited bytes make it a new unresolved record.

`workspace list` is a read-only report and stays successful when the index is degraded:
the payload carries `index.complete=false` with `index.code="workspace_index_incomplete"`
(mirrored as a top-level `code`/`warning`, and as a `WARNING:` line in text output), plus
an `on_disk` block enumerating every directory under the deployment root
(`$SANDBOX_HOME/deploy-src`) with `path`, `indexed`, `workspace_id`, `modified_at`,
`age_seconds`, and `size_bytes`. Sizes are `null` with a `size_reason` unless
`--measure-sizes` is passed, and even then the walk is bounded by entry and time budgets
(`size_budget_exhausted` / `size_deadline_exceeded` rather than a hanging `du`). This
keeps unindexed deployment storage visible for reclaim decisions. Degradation is not
weakened anywhere else: `workspace status`, create, reset, destroy, and migration apply
still refuse a degraded or non-ready record.

Remote CI is a durable parent/child submission. Sandbox preflights the workflow
and blocks named incompatibilities until explicitly accepted, deploys the exact
working tree once, then creates one isolated retained-log child per selected job
and matrix cell. Inspect `parent_job_id` and each child with `job-status` and
`job-output`; the submitting SSH/MCP connection never owns the workflow pipes.
The co-located `act` adapter runs on the remote host, which must advertise
`job.exec` and have any workflow-specific credentials configured there. The
remote provisioner installs `act`; GitHub's `actions/upload-artifact` is
converted to Sandbox's retained job-artifact collection because a self-hosted
`act` runner has no GitHub Actions runtime token. Remote CI preflight accepts only literal
project-relative upload paths with `if-no-files-found: error`; globs, expressions, and
unsupported upload options produce named blocking differences before execution. A path
under `${{ runner.temp }}` blocks with `sandbox.artifact-runner-temp-unsupported`: write
the file into the workspace instead (for example `.ci-artifacts/<name>`) and upload that
path. A path that still holds an expression is never collected; the submission reports it
under `uncollectable_artifacts` instead of retaining an empty phantom directory. Safe mode
classifies steps by command, not substring: only `git push`, `svn commit`, npm/pnpm/yarn
`publish`, `gh release create|upload`, `twine upload` and similar publishers, a script or
target named exactly `deploy`, `publish`, `release` or `release:publish`, and deploy-class
actions are neutralized; `release:check`, `release-candidate.py` or a `releases/download`
URL are not. Literal artifact directories are
stored as deterministic bounded tar archives. CLI `--output-file` retrieval reads
all bounded pages into a temporary file, validates declared size and SHA-256, then
atomically publishes it; MCP artifact reads remain one bounded page per call.
Parent status preserves `aggregate`, frozen original `children`, and `result_json` while
adding a normalized terminal `result` capped at 256 KiB. Persisted child references carry
outcome, output completeness, artifact/difference counts, and cleanup state; full current
detail remains in `children`, and linked retries appear separately in `retry_attempts`.
Aggregate-parent retry returns `aggregate_retry_unsupported`; child retry reuses the
durable bounded submission snapshot without mutating prior terminal attempts.

Generic Compose instances have enforced default limits of 2 CPUs, 4 GiB RAM,
and 512 PIDs. The remote durable scheduler admits at most two jobs and checks
free memory/disk before starting another. Retrieve the authenticated, log-free
control-plane host snapshot with
`./sb remote service diagnostics <remote> --json`.
Add `--processes` for an opt-in, service-backed read-only snapshot grouped by the sanitized
`comm` name. It reports bounded process and optional Docker rows without command
lines, arguments, environment, paths, or sudo. CPU is the `ps` lifetime average;
RSS can double-count shared pages, host and container rows overlap, and the
point-in-time views can drift immediately. `comm` grouping is heuristic and its
CPU sum can exceed 100% on multicore hosts. This requires diagnostics schema 2;
update an older installed remote through the supported Sandbox lifecycle first.

Open the local dashboard with `./sb web`, then choose a configured remote from the
host picker. Its inventory page shows hosted apps, Sandbox dev instances, RAM, load
and disk first; the storage breakdown, other measurements, and the process and
container tables sit in collapsed sections below. The quick snapshot is cache-only and
may be partial; **Full rescan** performs a bounded deep refresh through the authenticated
service. Redraws from the 30-second poll patch the page in place, so open sections,
menus and typed text stay as they are. Unknown and overlapping values are shown as unknown/non-additive rather than
treated as safe cleanup candidates.

The dashboard uses a loopback HTTP BFF with one in-flight refresh per resource and
completion-based polling (30 seconds after the previous refresh finishes). Remote
summaries load independently from the slower local-instance status probes, so a
configured remote appears in the host rail promptly; its full inventory remains lazy
and bounded. It does not open a WebSocket: the expensive operation is the host
inventory itself, so a push channel would not make that scan cheaper. A future event
stream can be added behind the same single-flight cache if remote services begin
emitting incremental changes.

For the exceptional case where an operator must run a command directly on a host,
use the explicit CLI escape hatch. It is never used internally and is not exposed as
an MCP tool. Every direct SSH command requires `--confirm`, including read-only
diagnostics, and a short `--reason`:

```sh
./sb remote ssh <remote> --confirm --reason "diagnose service" --command 'systemctl --user status sandbox-remote-mcp'
```
Normal diagnostics, resource probes, dashboard inventory, and future service-backed
operations never fall back to it.

Projects whose service startup bootstraps dependencies can declare a bounded
`compose.startupTimeoutSeconds`; persistent workspaces can additionally opt
into `compose.recreateOnEnsure` to rerun that bootstrap after each deployed
source revision while retaining named volumes.
If the health deadline expires, the durable result includes a bounded tail of
### Instance-scoped server configuration fragments

Use the CLI-first `sb server config` command family to apply, inspect, list, and
revert web server configuration fragments without manual container or SSH edits:

```bash
./sb server config apply --name page-cache --file ./page-cache.conf
./sb server config list --json
./sb server config show page-cache
./sb server config show page-cache --content   # deliberate exact stdout; incompatible with --json
./sb server config show page-cache --output ./exported.conf
./sb server config revert --name page-cache
```

For generated nginx plugin rules, the operator can grant
`wordpress-plugin-rules-v1` in the machine's `server_config.authorities`.
Pass `--authority wordpress-plugin-rules-v1` when applying the fragment.
See [plugin rules authority](docs/sandbox-config-reference.md#plugin-rules-authority-nginx).

- **Scope & boundary**: Strictly instance-scoped. Modifies only the instance-specific
  container configuration mount; host Caddy, host DNS, and global server settings are
  never modified.
- **Safety & validation**: Input is parsed and validated in an isolated exact-image container
  (`--network none`, read-only root) before activation. Post-validation reload failures
  automatically restore the prior generation.
- **Content protection**: Default inspection channels (`list`, `show`, `--json`, logs,
  error messages) emit bounded metadata only. Exact bytes are emitted only upon explicit
  `--content` or `--output`.
- **Compatibility**: Supports `nginx` and `litespeed`. Unsupported web servers (`apache`,
  `herd`) are refused fail-closed with `server_unsupported`. Server configuration is
  CLI-first and intentionally not exposed as an unconstrained MCP tool to avoid unauthorized
  web-tier mutations.

Use the same runtime operations without an MCP client:

```bash
./sb guide --project-dir .        # runtime-aware command catalog
./sb skill show sandbox-cli       # CLI-first operating skill
./sb ensure                       # start/reconcile local instance
./sb ensure --json --reveal-login # ...and emit a usable admin autologin URL
./sb exec -- sh -lc 'npm test'    # WordPress wp service or Compose public service
./sb exec --project-dir <dir> -- sh -lc 'npm test'  # select project from any cwd
./sb deploy --remote <name> --ensure --expose
./sb wp --remote <name> --project-dir . --timeout 60 -- plugin list
```

WordPress deploy uses the plugin sources in `sandbox.config.json`. Existing remote
WordPress instances with nested source binds need one `sb apply` on the remote to
adopt the mount layout that follows source refreshes. See the
[source mount configuration](docs/sandbox-config-reference.md#plugin-source-mounts).

`--json` output is redacted: every credential-shaped field, including the
`sandbox_autologin` token inside `login_url`, comes back as `[REDACTED]`. This
applies to `sb apply --json`, even when you target a non-default instance.
Apply never returns a usable login URL. Test
harnesses that need to open an admin session without a password pass
`--reveal-login`, which restores `login_url` alone (other credentials stay
redacted). A local instance qualifies when its host is loopback-bound; a remote
ensure record qualifies on the flag, which is forwarded to the VPS so its own
redaction runs after. A revealed URL for a publicly exposed instance is an
admin credential — keep it in a gitignored descriptor, out of logs and commits.
With `--json`, stdout carries only the final JSON document. Progress from
`ensure` and from the child processes it runs (compose, wp-cli) goes to stderr,
so a caller can parse the whole of stdout. That progress is redacted the same
way, with or without `--reveal-login`: the flag only changes the final document.

If `login_url` carries a `sandbox_autologin` parameter, the same JSON document
also contains the derived `login_url_redacted` boolean. It remains `true` for
placeholders, already-redacted input, unusable/non-loopback local URLs, and
failed reveals; only a successful explicit `--reveal-login` produces `false`.
It derives from a boolean-only classification of raw input before redaction;
any producer-supplied status is discarded. That classification never emits the
raw URL or token; a validated URL is emitted only by explicit `--reveal-login`.
Remote reachability checks are read-only and strict: one non-multiplexed
`ssh ... true` probe, bounded to a 15-second connect timeout and 20-second
overall timeout, with no stateful transport fallback. `./sb remote list --json`
also reports a safe reachability state and measured latency so a timeout is not
collapsed into a generic unreachable result.

`./sb mcp --project-dir .` remains available for an MCP-capable client. It is
runtime-scoped: generic Compose projects do not load WordPress tools, and
WordPress projects do not load generic container-exec tools.

## What Claude can do — the MCP tools

After `setup`, the single `sandbox` server exposes these against the live stack.
**Every tool takes `project_dir`** (the agent passes your plugin's root, or cwd)
and resolves the target instance from the registry — booting one if needed.

| Tool | Purpose |
|------|---------|
| `ensure_instance` | Boot (create-if-missing) the instance for a project dir; a ready Docker instance attests source mounts and verifies WordPress install state before returning. Mount drift/refusal returns `instance_mount_drift` or `instance_mount_state_unavailable`; an indeterminate install probe returns `instance_install_state_unavailable` with `mutated:false` and no writes. |
| `destroy_instance` | Permanently delete an instance (containers, DB volume, wp dir, registry) |
| `recreate_instance` | Destroy then immediately recreate — clean WP install from current config |
| `run_tests` | Run the plugin's phpunit tests on the external WP harness → pass/fail + failures |
| `run_plugin_check` | Run WordPress.org's Plugin Check, gated by a committed baseline → pass/fail + new findings (see `docs/plugin-check.md`) |
| `remote_deploy` | One-way, on-demand push of local project state to a registered remote VPS (see `docs/remote-hosting.md`) |
| `wp_cli` | Run any `wp` command |
| `wp_exec` | Arbitrary shell in any container (composer, npm, php, …) |
| `wp_rest` | Call the WordPress REST API (pre-wired app password) |
| `http_fetch` | Lightweight anonymous HTTP probe — status, headers, body, redirects |
| `visit` | Headless Chromium; auto-logs in on `/wp-admin/`. Returns status + DOM + iframes + console + network + optional screenshot |
| `db_query` | Run SQL — writes require `mutate: true` |
| `snapshot` / `wp_reset` | Capture a named snapshot (`db_only: true` skips uploads) / reset to protected `@install` (`confirm: true`) |
| `tail_log` | Tail `wp-content/debug.log` |
| `fs_read` / `fs_write` / `fs_list` | Read/write files under the instance's WP dir |
| `mail_list` / `mail_get` | Read Mailpit (test SMTP inbox) |
| `focus_get` | The project's focused plugin and available skills; pass `include_claude_md=true` when the project guide is needed |
| `activate_plugin` / `deactivate_plugin` | Toggle plugins |
| `import_content` | Import a WXR XML from `runtime/seeds/` |
| `load_context` | Pull the full sandbox `CLAUDE.md` on demand |
| `load_skill` | Pull a skill (`fix`, `bug-repro`, `snapshot`, `wp-debug`, `wp-pilot`, `fluentboards`) |
| `load_workflow` | Pull a workflow (`build-feature`) |
| `feedback_submit` / `feedback_list` | Send or inspect bounded, secret-redacted agent feedback stored as untrusted machine-local data (see `docs/feedback.md`) |

Plus Claude's normal `Read`/`Write`/`Edit` reach the plugin source on disk —
bind-mounted into the container, so edits are live with no rebuild.

You can also invoke skills as slash commands, e.g.
`/mcp__sandbox__activate` (load the full operating guide) or
`/mcp__sandbox__fix <task>` (one-pass bug-fix loop).

---

## Managing instances

Instances are created per-project by `init`/`ensure`; the browser dashboard also offers
a local **Create an instance** form backed by the same `ensure` operation. Remote
creation remains unavailable until the remote lifecycle service exposes it. Dashboard
and wp-admin actions in one `sb web` process run one at a time; a job that has to wait
says so in its console, and a console command that never exits holds up the rest until
that `sb web` process restarts.

A second action on a busy instance is refused rather than queued, except `logs`, `status`,
`doctor`, `introspect` and creating an instance, which wait their turn; waiting jobs run in no
guaranteed order. Locks and refusals are per `sb web` process: `sb up` starts a bridge process on 8765
and a later `sb web` binds 8766 as a second process, so a dashboard on 8766 and wp-admin on 8765 do not
serialise or refuse each other. CLI and MCP do not claim either. An instance created before this
change keeps its old wp-admin snapshot page, where a refused delete shows no message, until it is
recreated. An action that marks its instance busy, such as start, stop or a server switch, is
reported as possibly still running after 15 minutes with no answer, and its later result is not
shown in that tab.

You can view and drive instances with:

```bash
./sb instances            # list every per-project instance + status + URL
./sb instance list        # discoverable singular alias for the same inventory
./sb dashboard            # full-screen TUI: start/stop/restart/open/focus/delete
./sb web                  # the same dashboard in the browser (127.0.0.1:8765)
./sb web --host tailscale # serve it to your tailnet, with full control (docs/remote-hosting.md)
                          # its Stacks & sites page (/hosting) lists every stack's servers, read-only
                          # with each copy's lifetime, owner and time left (spec 077), read-only
                          # --allow-host NAME also accepts a tailnet-only proxy's name (repeatable)
./sb instance suspend <name>  # graceful stop; idle_stop is the resolved default
./sb instance resume <name>   # start a provisioned instance and wait for readiness
./sb instance delete <name>   # tear one down (containers, volume, files, registry)

# Remote inventory and exact-name teardown (never glob remote runtime paths):
./sb instances --remote <name> --json
./sb instance delete <exact-instance-name> --remote <name> --yes
```

The dashboard layout selector switches between Workspace, Infrastructure and
Native. Choose Auto, Light or Dark for the color scheme. Auto follows the system
and defaults to dark in Infrastructure. The browser remembers these preferences.
Use Cmd+K or Ctrl+K to find a host, stack, instance or page. The Runs page
shows durable jobs and bounded diagnostic output. On joined remotes, Runs uses
the authenticated control service with an SSH fallback. Activity tracks
commands started in the current dashboard process. Open Settings to choose
appearance and inspect registered connections. Usage & feedback shows aggregate
local review counts even when session statistics are unavailable.

The [Rust desktop app](docs/desktop-rust.md) shares this dashboard and adds a
native project-folder picker. It supports an external dashboard and optional
managed startup on Unix. The managed listener binds a private loopback port,
skips automatic migration and drains accepted tasks on disconnect.
The [previous macOS shell](docs/desktop-app.md) remains available during platform validation.

Request wake defaults on for newly resolved Docker instances. Set
`instanceLifecycle.mode: "always_on"` to opt out and pin an instance on.
Clean-URL setup installs and enables the per-user activation service before
eligible Caddy routes authorize readiness through stock `forward_auth`. The same
service scans idle routes and gracefully suspends them only after live runtime,
established HTTP/WebSocket connection, durable-job, and WP-CLI lease checks
pass. Missing evidence pins the route. A WordPress route is ready when Docker
lists its `wp` container running, and asleep when it lists it exited or created.
An engine that does not answer leaves the route unknown: it is never suspended,
and a request still wakes it. A route is suspended only while the default Caddy
proxy serves clean URLs and its Caddyfile entry passes through the gateway; an
entry rendered while the gateway was down keeps the route running until the next
`sb up` or `sb domains up` renders it again. A site that is running when the
gateway starts is suspended after `idleAfterSeconds` (default 1800) with no
activity. Requests through the gateway, durable jobs and `sb wp` commands count
as activity; a direct `127.0.0.1:<port>` client counts only while a connection
is open when the scan runs, and `sb test`, foreground `sb exec` and Xdebug
sessions do not count, so set `instanceLifecycle.mode: "always_on"` for a site
used that way. A ready site stopped outside the gateway (`sb stop`, `docker
stop`) is not woken by requests; start it with `sb up`. Invalid catalogs or an
unhealthy authority retain direct/previous Caddy routes. Existing registry rows
adopt the default only on normal `ensure`/`apply`. Remote wake and function/FaaS
adapters remain future work. The supervised authority refreshes its catalog from
the current registry/config on authenticated activation requests and scheduler
cycles, so it does not keep serving a stale route snapshot after an instance is
created, changed, or removed. Liveness stays independent of registry I/O; a
failed refresh revokes the previous route allowlist until the source is readable
again. Caddy clears the original query from its cloned activation request; after
activation, the instance proxy receives the original path and query unchanged.

```bash
./sb activation status
./sb activation status --json
./sb activation scan --dry-run
./sb activation enable
./sb activation disable
```

`activation enable` treats a healthy loopback authority as success even when a
macOS service-manager transition reports a transient non-zero result; the JSON
response may include a warning while the supervisor is already serving.

Each instance can run a different **web server**, and you can switch in place
without re-importing content:

```bash
./sb server <name> nginx        # apache → nginx (adds the nginx sidecar)
./sb server <name> litespeed    # → OpenLiteSpeed
./sb server <name> apache       # → back to apache
```

### Clean URLs — Docker/Caddy by default

The default provider is Sandbox's own Caddy proxy plus Sandbox-owned DNS, on every
platform and for every runtime. One optional setup upgrades every instance to a
trusted, no-port URL:

```bash
./sb domains setup            # default provider: Caddy proxy + *.tst resolution
./sb domains use              # show the active provider
./sb domains use herd-valet   # opt in to a host incumbent instead (switchable anytime)
```

Host-incumbent adoption is opt-in and has its own read-only planning surface:

```bash
./sb domains plan --project-dir .
./sb domains apply --project-dir .   # first mutation asks only in a terminal
./sb domains cleanup --project-dir . # compare-before-remove; safe to retry
```

Adapter proof tiers gate adoption only, never the default path. The instance stays
usable at `http://localhost:<port>` when the selected provider is unavailable.

The proxy container (`sandbox-proxy`) exists only to give local Docker instances
those no-port names, so it runs only while one needs it: `sb up` starts it,
`sb down` / `sb instance delete` stop it once nothing is running, and it does
not come back on its own after Docker restarts. See
[the clean-URL default](docs/clean-url-default.md) and
[domain resolution](docs/domain-resolution.md).

---

## Daily commands

```bash
sandbox init              # in a plugin dir: config + instance + test harness
sandbox ensure            # boot/refresh this project's instance
sandbox apply             # reconcile THIS project in place (cwd or --instance)
sandbox test [-- <args>]  # run the plugin's phpunit tests (pass extra phpunit args after --)
./sb focus <plugin>       # mark which plugin is focused (for Claude)
./sb open [admin|site|mail]  # open in browser (default: admin)
./sb visit <url> [...]    # load any URL in headless Chromium, report DOM/console/iframes
./sb snapshot <name> [--db-only]  # save DB + uploads, or fast DB-only state
./sb restore <name>       # restore a saved snapshot
./sb reset --yes          # restore the protected post-install DB baseline
./sb update               # git pull the project repo this instance tracks
./sb xdebug on|off        # toggle step-debug (port 9003, host trigger)
./sb zip [--dev|--clean]  # build the distributable plugin zip (see docs/plugin-zip.md)
./sb doctor [--instance NAME|--label LABEL] [--json]  # audit one local instance + controller health
./sb status               # which containers + project + focus are active
./sb status --instance <name> --json  # inspect a known local instance from any cwd
./sb status --project-dir <dir> --json  # inspect a registered local project from any cwd
./sb status --remote <name> --instance <remote-instance> --json  # inspect a known remote instance directly
./sb down                 # stop containers (state preserved)
./sb clean                # stop + wipe DB volume (start fresh)
```

Remote project status is read-only. If the selected remote workspace has no
registered Sandbox instance, the command reports that state and points to
`./sb instances --remote NAME --json` to inspect the remote inventory; it does
not create or register an instance.

For WordPress projects with `phpExtensions`, `sb up --instance NAME` verifies
or rebuilds missing Sandbox-managed child images before starting the stack.
Sandbox builds those child images locally instead of expecting the registry to
host their generated tags.

Run `./sb` with no args for the full list. `doctor` runs on the local controller and
intentionally has no `--project-dir`, `--local`, or `--remote`; run it from the project
directory, or resolve the registered instance with `./sb instances --project-dir DIR --json`
and pass `--instance NAME`. Most instance-scoped commands accept
`--instance <name>`; project-routed `ensure`/`test`/`init` use
`--project-dir <dir>` (and `--label` where supported). Use
`sb apply --instance NAME` to reconcile that exact named instance and its
registered label.

`snapshot` exports from the selected instance's already running database. It does
not regenerate Compose files or start/recreate the web tier. If the existing
database or generated stack is unavailable, inspect `sb status --instance NAME`
and start that instance with `sb up --instance NAME` before retrying. `snapshots`
only lists retained artifacts; it does not prepare or reconcile a stack.

Snapshot replacement keeps the old dump until the new capture is published.
If the process stops during publication, a `*-previous-*` snapshot can remain
in `sb snapshots` and is available through the normal restore command. Explicit
`sb reset --rebaseline` propagates capture failure and also avoids stack
regeneration; automatic provisioning baselines remain best-effort.

`sandbox test` / `./sb test` dispatches plugin test modes: `auto` resolves to
`unit` or `integration`; `integration` provisions and runs the external
WordPress/PHPUnit harness, while `unit` runs plugin unit PHPUnit with the runner tools. Declared Compose modes and
`matrix` are separate execution paths; none run Sandbox's own Python tests. To test
this checkout, use `./sb selftest` for the full Python gate (35-minute limit)
or the focused stdlib
`unittest` commands in
[`tests/README.md`](tests/README.md), for example:

```bash
./sb selftest
.cli-venv/bin/python -m unittest tests.test_cli.TestResolutionGate -v
.cli-venv/bin/python -m unittest discover -s tests -p 'test_hosting_image_activation*.py' -v
.cli-venv/bin/python -m unittest tests.test_architecture_boundaries tests.test_owned_storage_architecture -v
```

For an opt-in timing comparison with two isolated worker processes, see
[Measure suite time](tests/README.md#measure-suite-time).

---

## Configuration

Two layers:

- **Per-project** `sandbox.config.json` (in the plugin repo, canonical) +
  gitignored `sandbox.config.override.json`. This is what makes a plugin a
  sandbox project. See [`docs/sandbox-config-reference.md`](docs/sandbox-config-reference.md).
  A descriptor in another checkout directory can be selected with
  `--project-dir DIR --config-file path/to/sandbox.config.json` for
  ensure/apply/test; the path must stay inside `DIR`.
- **Machine/global** [`sandbox.yml`](sandbox.yml) — ports base, admin creds,
  image defaults. Per-machine overrides go in the gitignored `sandbox.local.yml`:

```yaml
defaults:
  plugins_home: "$HOME/dev"     # where cloned plugins live
  pro_plugins_home: "$HOME/Sites/plugins-pro"   # shared Pro store, offered on demand
  github_org: "your-org"
```

Sandbox validates this machine-local YAML before using it. Under a shared lock,
each write compares the version its operation read with the latest file, merges
independent concurrent updates, then uses a validated temporary file and atomic
replacement. Conflicting edits fail safely for retry. The previous valid file is
retained at `$SANDBOX_HOME/sandbox.local.yml.bak` with owner-only permissions.
Parse errors report the file and line and point to that backup without printing
the source line. `sb feedback submit` remains available while machine config
needs repair.

`pro_plugins_home` (default `~/Sites/plugins-pro`) is the one directory holding Pro
plugin copies. `./sb deploy` and `./sb remote plugins <name>` mirror it to a remote
host so every instance there lists the same slugs on **Plugins → Sandbox On-Demand**
— see [`docs/remote-hosting.md`](docs/remote-hosting.md).

Native hosted WordPress login links remain expiring and one-time by default.
`./sb host login-url --confirm --permanent` explicitly issues a reusable link with
no expiry for a declared WordPress `autologin` target. Issuing another link revokes
the previous one. Local auto-login and generic login-service behavior are unchanged.
See [hosted WordPress login URLs](docs/remote-hosting.md#hosted-wordpress-login-urls)
for HTTPS transport, supported options and revocation limits.

CPU-heavy hosted application images can be built on a faster Linux controller:

```bash
./sb host image build-local --project-dir /path/to/app --environment development --revision "$COMMIT" --json
./sb host image push-local --remote xcloud-london --receipt /path/from/previous/result/receipt.json --confirm --json
./sb host apply --project-dir /path/to/app --environment development --remote xcloud-london --local-images sha256:REMOTE_RECEIPT_DIGEST --confirm --json
```

Add `--receipt-version v2` to `build-local` to export one shared raw image
bundle. V1 remains the default. V2 output uses a separate `v2/` directory, so
retained v1 receipts remain available for rollback. See
[shared bundle transport](docs/remote-hosting.md#opt-in-shared-local-image-bundle-pack-9)
for membership checks, timeout sizing, and transfer reporting.

The first command creates artifacts, the second only stages and verifies them,
and only `host apply` can claim deployment. The environment must declare
`compose.build: false`; Sandbox never falls back to a remote build or pull.
Transfer gates readiness against the locked registered target, honors one
aggregate deadline and the configured remote storage floor before its first write, and
holds a dedicated remote-engine lock through image load and receipt publication;
receipt-bound apply takes the same engine-wide lock before delivery admission
and holds it through runtime convergence. A busy engine refuses; lock loss or
interruption remains unknown until the
same receipt is freshly observed. A remote worker fence blocks new owners until
an interrupted image load exits. Apply verifies the remote Compose render using
its actual environment and override against receipt references and exact image
IDs. Local rendering refuses image references dependent on Docker client
selection variables; receipt target paths require safe hosted slugs.
Unexpected transfer exceptions return a nonzero JSON envelope with
`local_images_transfer_unknown`, without exception text. Publication may already
have completed; retrying the same local receipt freshly verifies and skips exact
remote images rather than resuming archive bytes. Do not delete remote locks or
receipts manually. See the [transfer contract](docs/remote-hosting.md).
Remote-command refusals report their exit status and a bounded, redacted
remote stderr diagnostic (never stdout). If v2 reconciliation reports
`unsafe reservation ledger`, see the [legacy-ledger permission repair](docs/remote-hosting.md#local-image-remote-command-failures)
before retrying; keep the strict ownership and writable-bit checks.

Immutable multi-image activation prepares private candidate configuration without
overwriting retained deployment inputs. See the [v2 activation contract](docs/immutable-image-plan-set-v2.md)
for source binding, replay limits and required initializer execution proof.
An effect-entered incident stays fenced until recovery proves its outcome or an
operator completes the separate [settlement procedure](docs/image-activation-settlement.md).

For ordinary hosted deployments, `./sb host diagnose --remote NAME --json` is a
read-only status view. Add `--initializer SERVICE` to inspect one declared setup job
without rerunning it; foreign evidence includes a bounded identity-mismatch reason.
New apply-log entries include UTC phase timestamps and exit codes. See the
[remote-hosting guide](docs/remote-hosting.md) for the full evidence limits.

There is **no central project catalog** — each plugin self-describes.

### Network exposure

A WordPress instance's ports (web server, MariaDB, Mailpit, and the OpenLiteSpeed
console) are published on `127.0.0.1` only. On Linux the web server port is also
published on Docker's `docker0` gateway so `host.docker.internal` keeps working; when that is not
possible (rootless Docker, a VM engine), Sandbox says so in one line. To open one
instance to the network on purpose, for testing from a phone or a shared demo, set
`"exposeToNetwork": true` in the project's own `sandbox.config.override.json` (the
machine-wide config cannot set it, and deployed copies on a remote never expose), then
run `./sb apply --project-dir DIR` and `./sb up --instance NAME`. Existing instances
move to the loopback binding only when their containers are recreated
(`./sb up --instance NAME`; data is kept). `./sb status` compares the configured
binding with what the running containers publish and names that command when they
differ. See [network exposure](docs/sandbox-config-reference.md#network-exposure-exposetonetwork).

### Clean URLs and host ingress

Host ingress adoption is the opt-in alternative to the default Docker/Caddy provider
(`./sb domains use <provider>`); see [the clean-URL default](docs/clean-url-default.md).

`./sb domains ingress support --json` lists host products and their current proof tier;
`detect`, `status`, and `plan` are read-only. A product being detected does not mean Sandbox
may alter it: only an adapter with a documented control surface and accepted live proof can
become adoptable. A machine-local ingress override, when configured, beats a committed
project pin; an unavailable explicit pin returns the per-port URL rather than selecting a
different host service.

Route adoption requires a verified DNS handoff, interactive consent on first use, and an
owned route record. `cleanup` and `reconcile` remove only unchanged owned routes; drift or
an unavailable incumbent retains non-secret recovery state. In CI/MCP, pending consent or
credentials returns immediately and never prompts. See [host ingress adoption](docs/host-ingress.md)
and the [configuration reference](docs/sandbox-config-reference.md#host-ingress-and-clean-urls).

The current mutation surface is deliberately narrow: Linux system Caddy, exact HTTP
hostnames, an already-enabled `/etc/caddy/conf.d/*.caddy` import, and an explicitly
installed owner-scoped helper. HTTPS, wildcard routing, and every other incumbent remain
unadvertised. The helper installation and pending live-evidence gate are documented in the
host-ingress guide.

---

## Shared remote workspace storage

Disposable remote development workspaces can opt into relationship-owned source
sync with explicit `sync start|once|status|stop|resolve` commands. Sync is off by
default, requires opaque project/workspace ownership, refuses credential-like
input before transfer, and keeps accepted/pending generations visible. Durable
job execution against synchronized generations remains fail-closed until an
enforced source authority is composed. See [remote hosting](docs/remote-hosting.md#agent-aware-source-sync).

Remote job workspaces share only immutable Git object files by hard link; their worktree,
refs, index, logs, and configuration stay private, with a complete-copy fallback for older or
unsupported layouts. Generic Compose projects can explicitly set `compose.nodeStore: true`
to receive one family-scoped `sandbox-nodestore-<family>` volume at `/sandbox-node`, with the
store and dependency-tree paths inside that same mount. Projects without the opt-in keep the
legacy overlay byte-for-byte, and BuildKit caches are separate and unchanged. The package
store is family-shared; each canonical runtime receives its own dependency-tree child so
sibling workspaces with different dependency versions do not share mutable `node_modules`.

Shared stores are never removed automatically. Use `sb resources plan
--node-store-family <canonical-family>` first, review its exact volume, size, and running
mounts, then apply that named plan only with `--confirm`. Wildcards, inferred families, and
broad volume pruning are unsupported. See [remote hosting](docs/remote-hosting.md) for the
compatibility, migration, and rollback checklist.

## Bringing your own CLAUDE.md and skills

Three attach points, all automatic:

1. **Sandbox `CLAUDE.md`** — the operating guide, loaded on demand via
   `load_context` (the compact summary ships every session via the MCP
   `instructions` field).
2. **Project `CLAUDE.md`** — a plugin repo's own `CLAUDE.md` (+ any
   `.claude/skills/<area>/SKILL.md`) is surfaced by `focus_get` for that project.
3. **Personal skills** — `~/.claude/skills/*/SKILL.md` are loaded by Claude Code
   itself, alongside the sandbox.

**Skills** (loaded via `load_skill('<name>')`): `fix`, `bug-repro`, `snapshot`,
`wp-debug`, `wp-pilot`, `fluentboards`. **Workflows** (`load_workflow('<name>')`):
`build-feature`. Each lives in its own folder with an uppercase entry file
(`skills/<name>/SKILL.md`, `workflows/<name>/WORKFLOW.md`).

---

## What lives where

```
sandbox/
├── sb                      # the CLI (Python — invoke as ./sb or `sandbox`)
├── sandbox_core.py         # shared core: per-project config + registry
├── sandbox.yml             # machine/global defaults
├── sandbox.local.yml       # per-machine overrides (gitignored)
├── bin/sandbox.js          # npm entry shim (execs the bundled sb)
├── package.json            # npm package (@alimuzzaman/sandbox)
├── packaging/              # Homebrew formula + packaging notes
├── docker-compose.yml      # managed by the CLI
├── runtime/
│   ├── wp-<instance>/      # each instance's WordPress install (bind-mounted)
│   ├── registry.json       # project-root → instance mapping
│   ├── test-suite/         # cached wordpress-develop phpunit suite
│   ├── test-tools/         # phpunit + composer phars + polyfills + wp-tests-config
│   └── seeds/              # demo content / WXR imports
├── plugins/                # default home for cloned plugin repos (gitignored)
├── mcp/wp-server/          # the Python MCP server + its venv
├── skills/<name>/SKILL.md  # role packs
└── workflows/<name>/WORKFLOW.md
```

The only state outside this folder: Docker's named volumes (cleared by
`./sb clean` / `./sb instance delete`).

---

## Troubleshooting

```bash
./sb doctor       # checks containers, WP, REST auth, MCP venv, symlinks, project, focus
```

- **REST auth fails** — re-run `./sb ensure` (regenerates the app password).
- **MCP server not connected** — `claude mcp list` should show `sandbox` as
  `✓ Connected`. If missing, re-run `./sb setup`. For the project-local
  fallback, `cat .mcp.json` (it points at `./sb mcp`).
- **A plugin "isn't found"** — make sure you've run `sandbox init` (or `ensure`)
  in its directory so it has a `sandbox.config.json` + a registered instance.
- **Container won't start** — `./sb ensure` resumes a stopped/half-booted
  instance in place; if Docker itself restarted (e.g. an auto-update), relaunch
  Docker and re-run `ensure`.
- **Fresh start** — `./sb instance delete <name>` then `sandbox init` again.

For everything else, ask Claude — it has `tail_log`, `wp_exec`, and `db_query`
and can usually diagnose itself.

---

## Roadmap

Joined tailnet controllers now discover and pin authenticated service and machine
identity. Ordinary access automatically repairs missing joined metadata and
adopts a front-door profile only when same-machine observations prove it. This
does not reprovision the server or copy its owner's bearer token. Status separates
HTTP admission from SSH access and unknown unit ownership. Tailnet SSH excludes
public/key-based fallback. Optional `./sb remote service refresh NAME --json`
remains available. See
[remote transport status](docs/remote-transport-status.md) for pin preservation,
runtime compatibility and remaining SSH boundaries.

- **Shipped** — Docker WP stack; the single `sandbox` MCP server routing by
  `project_dir`; per-project `sandbox.config.*` + on-disk registry;
  externally-provisioned phpunit harness (`sandbox test` / `run_tests`);
  `sandbox init`; server-aware version pins; headless Chromium with auto-login
  (`visit`); size-scaled `build-feature` workflow; one-pass `fix` skill;
  FluentBoards integration; Plugin Check; first-pass remote VPS hosting; managed
  Compose-host validation and confirmation-gated permanent Cloudflare DNS/TLS deployment;
  personal `~/.zshrc.secrets` support; npm +
  Homebrew + curl distribution.
- **Next** — protected recovery and Hermes/Lenzora acceptance remain operator-gated.
  Use the consolidated [release-readiness checklist](docs/release-readiness.md)
  before a release, then see [`docs/future-roadmap.md`](docs/future-roadmap.md)
  for deferred product work.

Re-run `./sb setup` after a global config change — it's idempotent.

Feature 046 host memory and swap monitoring, planning, apply, disable, history, and
safe rollback are implemented and verified against local and synthetic suites.
It uses authenticated control actions (`host_memory_*`) and never falls back to SSH.
See [resource monitoring](docs/resource-monitoring.md#remote-host-swap-and-memory-operations).
External acceptance gates (live Linux host mutations, reboot persistence, and production release)
remain explicit operator-gated steps; local and synthetic-provider passes do not claim live proof.
## Hermes Agent

Remote Hermes control is documented in [docs/hermes-agent.md](docs/hermes-agent.md).
Its optional public dashboard route uses Cloudflare Access and Tunnel while keeping
Hermes loopback-only; see the public-route section in that guide before any live apply.
Fresh `sb hermes setup` also prepares the Spark/Luna/Terra/Sol routed-worker profile;
provider authentication and gateway activation remain explicit operator steps.
Hermes scheduled state is reproducible from the committed cron catalog: use
`sb hermes cron reconcile --remote NAME` to preview, then repeat with
`--confirm --force-replace`. `sb hermes health` reports false-green provider
errors, catalog drift, competing gateway owners, and dirty managed worktrees.

Hosted image conversion can use [component data recovery](docs/hosted-data-recovery.md)
for encrypted PostgreSQL/storage checkpoints and isolated restore evidence.
Immutable image preparation exposes public authority discovery and an explicit
operator handoff; see [remote hosting](docs/remote-hosting.md).

### Resuming an interrupted v2 upload

Re-run the same protected command with its original sealed v2 receipt:

```sh
./sb host image push-local --receipt /path/to/receipt.json --remote NAME --confirm
# Explicit serial fallback; no automatic chunk retry or transport fallback:
./sb host image push-local --receipt /path/to/receipt.json --remote NAME --upload-streams 1 --confirm
```

V2 uses independently verified 8 MiB chunks (the final chunk can be shorter).
Chunks are retained separately; retry rehashes the inventory and sends only
missing/corrupt chunks, in any order. A killed controller or connection loses at
most unfinished chunks, rather than all earlier bytes. Completed chunk hashes
and the entire ordered bundle hash are checked before Docker load. The immutable
manifest/disk format is identical for one or eight streams. This resumes bytes;
it does not detach the orchestrator or attach an apply job.

`--upload-streams` accepts 1–8, default 8 for v2. Stream count 1 is the explicit
fallback. A bounded pool submits no more than that many sends and stops new
work on the first failure; there are no automatic chunk retries. Upload-owned
SSH masters authenticate serially, at least 250 ms apart, and are reused across
chunks. Transient setup refusal gets at most three attempts (1 s and 2 s backoff);
credential denial is never retried. A channel cannot silently open a fresh TCP
connection if its master is lost. Worst case: one upload-owned unauthenticated
connection at once, eight authenticated data masters plus lease/coordinator.
Masters exit normally or after 60 idle seconds following controller death.
Human progress shows active/configured streams, chunks done, retained/written
bytes and aggregate decimal MB/s. JSON `upload` exposes streams, chunk count,
uploaded/resumed bytes and elapsed seconds. `transferred_bytes` remains the
logical complete-bundle size. Registry/image mode is never an invisible fallback.

The same exclusive worker fence covers the entire operation. An ephemeral
same-UID Unix socket passes duplicates of its locked file descriptor to data
receivers with SCM_RIGHTS. Killing the coordinator cannot release that lock
while any receiver retains a copy. Receivers never unlock the shared description
or release reservations. The existing engine lease remains outside the session;
competing controllers refuse. Quarantine and mode 0400 precede Docker; failed or
unknown loads retain quarantine, chunk evidence and the reservation. No automatic
quarantine reset, host build or storage-floor bypass is added.

Successful load deletes its chunks before releasing its reservation. Idle failed
retention is limited to 2 GiB/four plans. Before later v1/v2 admission, unrelated
idle chunks and orphan image reservations are reclaimed under the engine lease
and exclusive worker fence; active writers or quarantine forbid cleanup.
Stale >24h plans also expire under that fence. Manifests use fsynced private temp
files and atomic rename; a torn manifest is immediately rebuilt from incoming
digest-bound metadata. Private 0700 directories, 0600 regular single-link files, bounded
manifests/cache and per-chunk locks reject unsafe paths or duplicate writers.
The full 3x storage reservation remains; chunks plus Docker import need no second
assembled tar. Retained bytes receive no admission credit, so retry is conservative.
Worker failures preserve safe code/phase/actual values and effect state, with
inspection/repair guidance, an exact resume command and no integrity bypass.
Old chunk handshakes refuse explicitly; v1/unbound legacy transport stays serial.

Eight data streams mean up to ten non-multiplexed SSH connections including the
engine lease and coordinator, plus sshd/session and Python receiver processes.
Data connections are per missing chunk, with at most eight active; no retry
storm is hidden. MaxStartups covers unauthenticated connections and can drop
new connections while other users authenticate. MaxSessions concerns sessions
within one connection, not a global eight-connection cap. Per-connection Python,
sshd/crypto/kernel-buffer memory and CPU require real-host measurement; bounded
1MiB receiver buffers alone are not the total cost. This shared-host cost must
be reviewed before rollout. Serial fallback does not bypass resource guards.

This source speaks protocol 25 with a new fingerprint. It installs no runtime,
changes no host limits and does not re-pin Lenzora; adopt only in the separately
owner-approved batched Sandbox migration. Whole-tar chunks do not implement
changed-layer-only transfer; future OCI/blob-aware reuse or signed registry
transport remains explicit and separately reviewed.

### Upgrading shared-bundle clients

V2 requires Docker >=25 with the containerd image store on the builder. Classic
and legacy stores use v1. V2 reserves 3x the full bundle under the engine lease,
reconciles proven orphan reservations before admission, and retains reservations
for uncertain imports until operator reconciliation. See the
[reservation lifecycle and self-contained recovery commands](docs/remote-hosting.md#v2-reservation-lifecycle-and-quarantine-recovery).

This checkout's current contract requires **protocol 25** (including parallel chunk resume). From the upgraded checkout,
migrate each runtime **before bumping client pins**, including for v1-only
verdict-gated commands:

```sh
./sb remote service migrate NAME --plan --json
./sb remote service migrate NAME --confirm --json
./sb remote service status NAME --json
```

Review the plan and explicitly authorize migration. Verify installed revision
and compatibility, then confirm the old pinned client still reports compatible
status before changing its pin. Protocol-13/14/15/16 runtimes cannot serve a
protocol-17 client. New runtimes still serve older clients; strict revision pins
require an exact revision match. Upgrading this checkout performs no migration.


### Derived build-secret fingerprints

A clean hosted deployment can declare a non-secret cache identity under
`deploy.derived_environment`:

```yaml
deploy:
  require_clean: true
  derived_environment:
    BUILD_SECRET_FINGERPRINT:
      provider: hmac_sha256_v1
      inputs:
        BROWSER_DSN: value
        UPLOAD_TOKEN: presence
        UPLOAD_ORG: value
        UPLOAD_PROJECT: value
```

`value` inputs may name `secrets.values`, `secrets.required`, or
`secrets.generated` destinations. Prefer non-confidential values such as a
browser DSN or an organization name. Validate and plan emit one warning listing
required/generated destinations used in value mode: the fixed public HMAC key
permits offline guessing of low-entropy inputs. The warning contains destination
names only, never resolved values or source names. This warning does not reject
semi-public required inputs such as Lenzora's NEXT_PUBLIC_SENTRY_DSN.

`presence` accepts inputs from `secrets.values`, `secrets.required`, and
`secrets.generated`. It encodes only whether the resolved string is nonempty;
it never hashes token contents. Required and generated inputs must resolve to
nonempty strings before the provider runs, so their presence bit is always
`true`: an absent input fails resolution rather than changing the fingerprint.
Use a `secrets.values` entry that can be empty when presence changes must
invalidate the cache. Lenzora's required SENTRY_AUTH_TOKEN uses the constant-true
case; rotating its value does not invalidate the cache. Unknown inputs, modes,
options, secret-destination collisions and derived-input chains are rejected.

Local image model observation rejects declared secret names as build arguments,
regardless of value length. Its additional substring exposure/normalization probe
uses only secret values of at least eight characters, to avoid false matches of
short strings inside fingerprints, paths and other public build metadata. This
heuristic cannot detect a short secret copied under an unrelated argument name;
pass secrets through Compose build secret mounts, never build arguments.

The provider uses HMAC-SHA256 with the fixed public versioned key
`sandbox.build-secret-fingerprint.v1`. Its message is UTF-8 compact JSON of
`[name, mode, value-or-boolean]` rows sorted by input name, with ASCII escaping.
The first 32 lowercase hex characters become the result. This is a deterministic
cache identity, not a secret MAC key or a confidentiality guarantee for
low-entropy inputs. No resolved input is logged or returned by the provider.

Sandbox resolves this value before Compose config observation and local build,
using the same private environment for both. When used as a Compose build arg,
the result contributes to the receipt's build digest. Apply-time model checking
recomputes it from current inputs, so a changed value or presence requires a new
receipt. Rotating a still-present token does not change the result. Runtime Env
revision checks remain specific to `pushed_commit_sha`; build fingerprints do
not require a running container environment variable. Plan output contains only
the derived key, provider name and resolution timing, not input values or results.

This provider changes the staged runtime revision. Upgrade through the supported
runtime lifecycle only as part of an explicitly authorized pin/runtime rollout.

### Read-only local-image storage admission

`./sb host image storage-admission --remote NAME --project lenzora --environment development --json`
reports provisional admission before a build. After building, use
`./sb host image storage-admission --remote NAME --receipt /absolute/receipt.json --json`.
The report includes free/floor/default reserve/live reserved/archive/estimate/margin
in bytes and GiB, the live reservation count, and `reservation_created: false`.
The reserve is the default estimate, not a second charge. V2 uses the full 3x
bundle estimate; v1 conservatively counts all archives at 2x. The same bounded
workspace-history estimate as admission is included. No Docker inventory or
nominal image sizes are used to infer recoverable space.

Inspection never takes reclaim or reservation locks. It scans history first,
then brackets one free-space measurement with matching ledger contents and
file/directory identities (including absent lock paths). A changed snapshot or
unsafe/unavailable evidence fails closed; an existing writer can continue freely.
Expired entries are counted against one sample time without pruning. The report
is explicitly an advisory point-in-time snapshot, not an admission or lease. It creates no reservation, file, directory or lease. Results are advisory;
the actual push must recheck and reserve. No cleanup runs automatically. Its
payload was introduced under control protocol 22. This checkout now declares
protocol 25; runtime adoption must be separately planned and owner-authorized.

Secret commands classify a denied project context as `project_root_not_allowed`
with a fixed remedy: use an allowed checkout or add its approved parent to
`SANDBOX_PROJECT_ROOTS`, then retry with the same `--project-dir`. Denied paths
and secret values are omitted; unclassified failures remain generic.

`./sb secrets project-context --project-dir /approved/prospective/checkout --json`
checks the same canonical root policy without loading a descriptor or secrets.
It supports a source checkout that has not been created yet and returns no paths.

Storage inspection converts home-resolution failures into a fixed
`storage_inspection_unavailable` response without transport diagnostics or paths.
Text output states passed/blocked/not-required and a bounded reason. Complete
measurements require a nonnegative integer live-reservation count and a positive
finite snapshot timestamp. V1 receipts with no configured floor skip measurement
and report `floor_applied: false`, matching push. V2 retains its default floor.
The inspection minimum uses the push's existing `MAX_RECEIPT_BYTES` constant;
the actual push policy is unchanged.
