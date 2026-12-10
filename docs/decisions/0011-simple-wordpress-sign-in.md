---
id: 0011
title: WordPress sign-in reads the stack record and its WordPress container, nothing from applies
status: proposed
updated: 2026-12-10
paths:
  - sandbox/hosting/magic_login.py
  - sandbox/hosting/server_login_url.py
  - sandbox/hosting/panel_access.py
  - sandbox/commands/hosting.py
  - sandbox/commands/ui_dash.py
  - sandbox/hosting/owner_panel_gate.py
  - sandbox/hosting/owner_panel_share.py
  - src/web/src/api.ts
  - tests/test_magic_login.py
  - tests/test_magic_login_e2e.py
  - tests/test_controller_sign_in.py
---

# 0011: WordPress sign-in reads the stack record and its WordPress container, nothing from applies

## Scope & Non-Goals

Covers the ways an owner signs in to a stack's WordPress: on a joined server,
the owner panel's "WordPress admin" button (`POST /api/hosting/sign-in` with an
owner request) and `sb host login-url` on a joined remote (`--here` on the
server); and for a stack a controller applied over SSH, that controller's panel
button (`panel_access.sign_in`) and its `sb host login-url --name|--target`
(added 2026-12-10). All of them call `sandbox.hosting.magic_login`; the
controller runs its `docker` calls on the remote over SSH (`ssh_runner`).

Not covered: share links (`sb host share create`, the panel's "Share this
stack"), which keep the share gate and all of its evidence; `login-url
--permanent`, login-service links (`--service`, `--email`, `--save-email`,
`--list`, `--revoke`, `--uses`), `--project-dir` targets, and targets the
controller does not record as stacks or that declare no WordPress autologin,
which keep the controller manifest path; and Sandbox-native `rexenv-site` targets with no container (no
stack uses one; sign-in refuses them as not running).

## Hard Constraints

- **Who may sign in does not change.** The panel still admits the request
  through `owner_panel_gate.admit` (the Tailnet panel peer and header checks).
  `login-url` still needs the controller's authenticated control call, the
  owner identity and marker check, and `--confirm`. On a joined server the
  stack must be recorded there for that remote; any other name is
  `sign_in_stack_unknown`. On a controller, a name it does not record keeps the
  controller manifest path (see Scope). Both refuse a stack whose
  `share.private` is true (`sign_in_private_route`, added 2026-12-10): its
  primary hostname answers only gate sessions, so the link could not open.
  The panel still refuses a stack whose `share.private` is true, and still
  needs the stack's opt-in, `share.agent_mint: true`, because any Tailnet device
  can reach the panel. It now reads that field from the rendered manifest, not
  from applied share state; without it the panel refuses `sign_in_not_enabled`.
  `login-url` never needed it. The panel refuses `sign_in_owner_mismatch` when
  it does not run as the recorded server owner.
- **The token never leaves its caller.** The panel and the controller make the
  token. Only its SHA-256 reaches the server process, the `docker exec` argv and
  WordPress. The link reaches only the panel's one-shot response or the
  controller's terminal. Audit rows carry the refusal code, never a token, hash
  or link. Every `login-url` path that can print a link refuses inside a
  durable job: the joined server path did already; the controller paths (this
  one and the manifest-path fallback) do since 2026-12-10.
- **WordPress keeps the existing mu-plugin** (`autologin.render_plugin`): hash
  pool in a site option, single use, expiry at most 3600 s, POST from the
  site's own origin. The v2 HMAC path stays in the plugin so old links keep
  validating until they expire.

## Decisions & Rejected Alternatives

- **Chosen: one sign-in path that reads only what logging in needs.** The stack
  record (`runtime/stacks/registry.json`), the `autologin` block and primary
  host of its rendered manifest, and the running container labelled with the
  stack's Compose project and the autologin service. Ten sign-in outages
  between 11-13 and 12-09 each came from evidence that guards applies, not
  sign-in: compose-file Git blob checks (`compose_file_uncommitted`), the
  `sandbox-login` loader matching the server's runtime
  (`owner_share_upgrade_required`), share rows and leases left
  `effect_unknown`, the lifetime record's commit, the panel's release path.
  Any update or re-lay could trip one.
- **Chosen: self-healing install on every sign-in, in two execs.** The first,
  `docker exec -i <container> php -d memory_limit=1024M -r INSTALL`, loads no
  WordPress code. It reads the plugin from stdin, writes it when missing or
  different, and prints the uid and gid that own the directory holding
  `wp-load.php`. The second, `docker exec --user <uid>:<gid> <container> php ...
  -r REGISTER`, boots WordPress with `SHORTINIT`, registers the hash and prints
  a marker. So `wp-config.php` and the `db.php`, `object-cache.php` and
  `advanced-cache.php` drop-ins run as the docroot owner, the user the web
  server runs them as, never as container root. A re-lay that drops or changes
  the plugin does not matter; an older plugin is replaced. The marker check
  catches a `wp_die` that exits 0.
- **Chosen: the controller path keeps its own authority.** The controller
  panel needs no `share.agent_mint` (it never did; it is not the Tailnet-facing
  server panel) and still refuses a stack whose `share.private` is true. Both
  controller paths need the remote's registration to be provisioned, and the
  SSH login user, which already runs the remote's applies, runs `docker`.
  `login-url` keeps `--confirm` and gains the durable-job refusal it lacked.
  A controller stack with a non-private `share:` block now gets a WordPress
  link; the old path answered `login_entry_required` there, because a share
  block declares a login service. The old path's
  `docker compose exec`, target writer lock, `host is not deployed` check,
  manifest validation and `host_state["autologin"]` write are gone from it: a
  neighbour's apply timed it out (`host_target_busy`, feedback a1cbd83d) and
  the `php -r` boot failed on one stack every time (3b7982c9).
- **Chosen: panel links live 120 s**; `login-url` keeps the declared
  `ttl_seconds` (or `--ttl-seconds`), because a person copies that link from a
  terminal.
- **Chosen: refusals carry their code.** The panel answers 409 with the code
  and fixed guidance, logs the detail to its journal and writes the code into
  the audit row (an unexpected error is audited as `exception_<Type>`, never its
  text). `login-url --here` returns the code from `magic_login`
  instead of rewriting it to `login_url_failed_after_install`.
- **Rejected: keep the share gate and relax single checks.** Each earlier fix
  did that, and the next unrelated check broke sign-in again.
- **Rejected: `docker compose exec`.** It needs the compose files,
  `environment.env` and the override to be present and parseable; a re-lay can
  change all three. The container labels are enough.
- **Rejected: WP-CLI.** Not every `wordpress` service image ships it; `php` is
  always there and the registration is three calls.
- **Retired:** `owner_panel_share.wordpress_admin`, its per-copy key cache
  (`runtime/share-links/owner-panel/wp-keys/`), the gate's `wp_admin` and
  `wp_admin_key` verbs and `bind(gate_verbs=False)`. Rows of kind
  `wordpress-admin` already in the share store still settle as before.

## Invariants / Traps

- The install program runs as the container's default user (root in the
  official image) in a directory the web user may write. It refuses a symbolic
  link at the plugin path or its directory (exit 77), and writes through a new
  file with a random name opened with `fopen(..., 'x')` (O_EXCL, so it never
  follows a planted name), under `umask(0022)` so no `chmod` follows a swapped
  link, then `rename`s it into place. The content is fixed and public. It runs
  `php -n`, so no php.ini or scan directory a site can write runs first.
- Known gap (accepted): only the plugin path and its directory are checked for
  links. A tenant that can write `wp-content` can link a parent directory, or
  swap `mu-plugins` between the check and the open, and so choose the directory
  where root writes the 0644 plugin file under its fixed name. It cannot choose
  the content or the mode, or overwrite a file with another name. Writing as the
  docroot owner too would close it.
- A WordPress directory owned by uid 0 refuses `sign_in_wordpress_owner_root`
  instead of running WordPress as root.
- The plugin's hash pool key comes from its own absolute path (`__FILE__`). The
  installer container and the web server must see the docroot at the same
  path, as RexEnv's `xs-rexenv.yml` mounts it.
- Several running containers of the service (a scaled service) each get the
  plugin; the hash registers in the shared database each time, which is
  idempotent. More than four refuses.
- A stack mid-apply can answer `sign_in_wordpress_not_running` or
  `sign_in_wordpress_failed` while its container is recreated; signing in
  again after the apply works. Sign-in takes no target lock.
- `sandbox-login` and the share window (`enabled_until`) no longer affect
  sign-in. `agent_mint` gates panel sign-in (from the rendered manifest) and
  share links (from applied state).
- Key files of the retired v2 path stay where they are: the host cache under
  `runtime/share-links/owner-panel/wp-keys/` and `.sandbox-autologin-keys/` in
  each container. The plugin honours a v2 link until its key's 24 hours end,
  so links minted before the migrate keep working that long; nothing mints new
  ones. The files are owner-only and can be deleted at any time.

## Pointers

- Code: `sandbox/hosting/magic_login.py` (`controller_sign_in` and `ssh_runner` for the
  controller), `sandbox/hosting/server_login_url.py:issue_here`,
  `sandbox/commands/ui_dash.py:_web_sign_in`, `sandbox/hosting/panel_access.py:sign_in_availability`,
  `sandbox/commands/hosting.py:_login_url_for_controller_stack`
- Tests: `tests/test_magic_login.py`, `tests/test_controller_sign_in.py`,
  `tests/test_magic_login_e2e.py` (real Docker
  WordPress; set `SANDBOX_MAGIC_LOGIN_E2E=1`)
- History: decision 0007 (the path this replaces for the panel button)

## Decision Log

- 2026-12-09: Proposed.
- 2026-12-10: The controller panel and controller `login-url` for recorded stacks use magic_login over SSH (fragile-gates audit finding 11).
- 2026-12-10: Share grants record the Docker daemon ID they were minted on (owner-panel journal binding `docker_daemon`; controller attempt ledger version 4, which reads version 3 rows with none). Absence (a gone or stopped gate, an unknown id, a missing key) settles a grant only on that daemon; otherwise it stays pending with `docker_daemon_changed`. Rows without the ID keep the previous checks. A panel session revoke or list on a stopped gate also checks it. A controller from before ledger version 4 refuses a version 4 ledger until updated.
