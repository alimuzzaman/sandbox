---
id: 0007
title: Direct Docker socket reads, lazy HMAC WordPress sign-in keys, and static front-door openers
status: accepted
updated: 2026-12-08
paths:
  - sandbox/hosting/docker_engine_read.py
  - sandbox/hosting/autologin.py
  - sandbox/hosting/owner_panel_gate.py
  - sandbox/hosting/owner_panel_share.py
  - sandbox/hosting/owner_share_store.py
  - sandbox/hosting/server_target_selection.py
  - sandbox/core/_hosting.py
  - sandbox/hosting/front_door/nginx.py
  - src/web/src/api.ts
  - src/web/src/ui/stack-signin.ts
  - src/web/src/main.ts
  - src/web/src/types.ts
  - src/web/src/pages/stack.ts
  - docs/owner-panel-sharing.md
  - tests/test_docker_engine_read.py
  - tests/test_autologin_pool.py
  - tests/test_owner_panel_gate_recheck.py
  - tests/test_hosted_noindex.py
---

# 0007: Direct Docker socket reads, lazy HMAC WordPress sign-in keys, and static front-door openers

## Scope & Non-Goals

Eliminates the dominant sources of wall-clock latency when opening WordPress
admin from the Tailnet owner panel (`POST /api/hosting/sign-in` followed by
`GET <request_path>?sandbox_autologin=1` -> `POST` -> `/wp-admin/`) without
reapplying existing stacks or altering wire protocols.

Non-goals:
- No controller protocol bump (`CONTROL_PROTOCOL_SPOKEN` stays at 32); no public
  REST or CLI schema changes.
- No relaxation of `owner_panel_gate` admission, lifetime/recovery checks,
  single-use enforcement, short TTL, same-origin CSRF checks, or private-gate
  refusal boundaries.
- No Docker write operations over the direct HTTP socket: mutations remain fixed
  `docker exec` commands through `GateGrant`.

## Hard Constraints

- **Socket read boundary:** Direct Docker Engine HTTP reads over `AF_UNIX`
  verify peer UID (`0` or `owner.uid`) via `SO_PEERCRED`, obey
  `local_runtime_selection().remote_only`, and whitelist only non-secret Compose
  labels, container ID, `Running` state, and `Cmd`. Container `Env` and `Mounts`
  are never read or returned.
- **No parent environment or host leaks:** Socket discovery triggers only on
  Linux with a real `ServerCliOwner` and explicit `DOCKER_HOST` (`unix://`) or
  `XDG_RUNTIME_DIR`, preserving mocked `subprocess` paths in tests.
- **Key custody and replay protection:** Per-copy v2 WordPress signing keys live
  only in owner-private `0700`/`0600` JSON files under
  `runtime/share-links/owner-panel/wp-keys/` (never in `operations.sqlite` or
  `audit.jsonl`), bound to `(project, environment, copy_id, wordpress_id, user,
  container_path, plugin_sha256)`. Each generated key uses a fresh 24-hex `kid`
  so OPcache cannot serve stale arrays across rotation. Every signed token
  carries a 16-byte nonce claimed atomically once via `INSERT IGNORE` on
  `{$wpdb->base_prefix}options` on `POST`.
- **Front-door privacy and noindex:** Static `GET` openers render only on
  non-gate `serve` hosts when `validated["autologin"]["request_path"]` is
  present, sit behind Basic Auth when configured, carry `no-store` /
  `same-origin` / CSP SHA-256 hashes, and preserve `X-Robots-Tag` and
  `X-Sandbox-Route` invariants on Caddy and Nginx.

## Decisions & Rejected Alternatives

- **Chosen (Docker socket reads):** `sandbox/hosting/docker_engine_read.py` reads
  `/containers/json` and `/containers/{id}/json` over one keep-alive `AF_UNIX`
  HTTP connection for `_observe_bound`, `_running_services`, and
  `inspect_server_exec_target`, falling back cleanly to Docker CLI when no owner
  socket applies.
- **Rejected:** Caching container IDs across clicks without re-observing the
  daemon, because container restarts or extra containers between clicks must still
  refuse before any effect or token mint.
- **Chosen (Lazy per-copy HMAC v2 keys):** `wordpress_admin` installs a
  24-hour key once via `wp_admin_key` (writing `sandbox-host-autologin.php` and
  `.sandbox-autologin-keys/<kid>.php` without booting WordPress/MySQL), caches it
  on the host in `wp-keys/<binding_id>.json`, and mints 87-char v2 HMAC tokens
  in-process on subsequent clicks after `parent.require_current()` proves the
  exact `wordpress_id` and copy are unchanged.
- **Rejected:** Minting keys unconditionally during `sb host stack up`, which
  would require reapplying every existing stack before taking effect.
- **Chosen (Zero-PHP static opener + early PHP include):** Caddy (`@sandbox_autologin_opener`
  at site level + `handle`) and Nginx (`map` + `error_page 418` + `location @sandbox_autologin_opener`)
  serve the CSP-hashed opener directly from the front door; un-reapplied PHP
  stacks exit immediately at `sandbox-host-autologin.php` include time on `GET`.
- **Rejected:** Submitting cross-origin `POST` straight from the panel tab, which
  would weaken `HTTP_ORIGIN` / `Sec-Fetch-Site: same-origin` CSRF checks.

## Invariants / Traps

- Caddy named matchers (`@sandbox_autologin_opener`) must be defined at the
  site-block level (not indented inside `handle`), with `\{` and `\}` escaped in
  backtick `respond` bodies and balanced braces so site-block parsers and Caddy
  v2 agree.
- Nginx `location @sandbox_autologin_opener` carries `add_header`, so it must
  include all site `noindex`/`X-Sandbox-Route` headers (`*ni_loc`) while
  `if (${prefix}_autologin_opener)` carries none.
- `WordPress` `$wpdb->prepare` treats unescaped `%` in SQL strings as format
  specifiers; pass `sb\_al\_n\_%` as a `%s` parameter during nonce cleanup.
- Existing 43-char hash-pool tokens and `wp_admin` remain supported for
  controller-path (`panel_access.sign_in`) and legacy callers.

## Pointers

- Code: `sandbox/hosting/docker_engine_read.py`, `sandbox/hosting/autologin.py`,
  `sandbox/hosting/owner_panel_gate.py`, `sandbox/hosting/owner_panel_share.py`,
  `sandbox/hosting/server_target_selection.py`, `sandbox/core/_hosting.py:caddyfile`,
  `sandbox/hosting/front_door/nginx.py:_render`
- Tests: `tests/test_docker_engine_read.py`, `tests/test_autologin_pool.py`,
  `tests/test_owner_panel_gate_recheck.py`

## Decision Log

- 2026-12-08: Accepted after independent security review and fixes: normalized
  socket container IDs to 12 hex to match `sb host exec` `selector_digest` and
  pre-upgrade share-link bindings, matched `docker ps` status filtering and
  `~/.docker/config.json` / `/var/run/docker.sock` context priority with
  `os.access` checks, restricted `autologin.request_path` to safe path characters
  with Nginx regex map keys and size guard, and hardened read-only `_load_wp_key`
  plus PHP 8 query handling.
- 2026-12-09: The owner panel's WordPress admin click no longer uses the lazy
  HMAC key path or `bind(gate_verbs=False)`; decision 0009 replaces it with
  `sandbox.hosting.magic_login`. The plugin keeps validating v2 tokens, and the
  Docker socket reads and static openers here still stand.
