# Per-Person Tokens for the Remote Control Service — PRD & Handoff

**Provenance**: Preserved verbatim in substance from retired Spec Kit branch `origin/feat/per-person-tokens` (`83050c21b`, 2026-11-09: `docs/research/per-person-tokens-handoff.md` and `specs/071-per-person-remote-tokens/prd.md`). Stored in `docs/plans/` so the remote branch can be deleted safely without touching frozen `specs/`.
**Status**: **PAUSED by the owner on 2026-11-09 (`NOT READY` / independent readiness review verdict: `REOPEN`). Do not resume without explicit owner approval.**
**Implementation state**: Zero code, zero tests, zero server changes. Only this PRD + handoff exist.

> **Scope may change on resume**: The owner moved remote control transport toward Tailscale first, which may narrow or change the requirements below. Confirm scope with the owner before resuming.

---

## 1. Problem, Motivation & Settled Owner Decisions

The Sandbox remote control service (`_run_streamable_http` in `mcp/wp-server/server.py`, `_BearerAuthMiddleware`) originally accepted a single shared bearer token (`SANDBOX_REMOTE_MCP_TOKEN` / `--token`), covering MCP plus `/diagnostics`, `/resources`, `/inventory`, and `/wp-cli`. Sharing one secret prevents per-person attribution and forces rotating every controller when removing one person.

### Verbatim Settled Owner Decisions (do not re-ask unless owner reopens)
- **Creation & SSH exclusion**: *"create Per-person tokens, anyone with ssh access can create it. they will not have ssh access/passthrough."*
- **Authorized capabilities**: Asked what a token may do, the owner chose **everything except SSH**, after being explicitly told that `job_start` and `instance_exec` remain open and every token holder could likely reach root on the server. Record this plainly in user docs and the security-review list; do not narrow it unilaterally.
- **Identity**: Free-text person label (bounded length, no control characters); no email list, no IdP/OAuth, no self-service sign-up.
- **HTTPS source upload**: Not built (owner did not choose it).

| Decision | Choice | Confirmed By |
| --- | --- | --- |
| Who can create tokens | Anyone with SSH access to the server | User |
| Token holders' SSH | None: no SSH session, tunnel, passthrough, or credentials | User |
| What a token may do | Everything except SSH (including `job_start` and `instance_exec`) | User |
| Identity | Free-text label; no email list | User |
| HTTPS source upload | Not built | User |
| Expiry | Optional, per token (none = lasts until revoked) | User |
| Shared bearer token | Keeps working unchanged; existing remotes (`xspeed-dev`, `xcloud-london`) unaffected | User |
| Revoked records | Kept and shown as revoked | User |
| Unsafe/corrupt store | Per-person tokens refused (`401`); shared token unaffected; warning logged | Assumption (for security review) |

## 2. Goals & Non-Goals

### Goals
- Operators (with SSH access) can create, list, and revoke per-person tokens on the server or from a controller over SSH.
- Store only a cryptographic hash of each token on the server (owner-only mode `0600` file under `$SANDBOX_HOME`, separate from `personal` secrets — never touch `personal` secrets). Show the raw token once on creation; never write raw tokens to disk, state, or logs.
- Every route protected by the shared token accepts valid per-person tokens; creations and revocations take effect without service restart. Constant-time comparison without early exit; revoked, expired, malformed, and unknown tokens return indistinguishable `401` (never `5xx`).
- No purpose-built feature yields SSH access, tunnels, passthrough, or SSH credentials; document remaining indirect host-access paths honestly.
- Attribute every request to its label (or shared token, unforgeably distinct) in service logs with no token value; record label for jobs/actions where cheap.
- Document how a token holder connects an MCP client and plainly state both capabilities and SSH-only limitations.

### Non-Goals
- HTTPS source upload for `deploy` / job flows.
- Scoped or role-limited tokens.
- Sandboxing `job_start` / `instance_exec` to prevent host access.
- Email lists, OAuth/IdP, self-service sign-up, or HTTP-based token minting.
- Giving token holders a working `sb` CLI on their local machine (they use MCP).
- Rotating/retiring the shared bearer token or mutating live servers without approval.

## 3. Product Scenarios & Acceptance Outcomes

### Scenarios (1–11)
1. **Create on server**: SSH operator creates token with person label + optional expiry -> raw token displayed once, only hash + metadata stored, works immediately without restart.
2. **Create from controller**: Controller with SSH access creates token on named remote -> raw token displayed once on operator terminal, written to no file on either machine.
3. **Token holder connects**: Configures MCP client with service URL + token per docs -> connects and uses exposed tools.
4. **Revocation**: Operator revokes by token id -> next request gets indistinguishable `401` with no restart; other tokens and shared token keep working.
5. **Expiry**: Expired token returns indistinguishable `401`.
6. **Listing**: Shows token id, label, created time, expiry, and state (including revoked); never shows raw token or hash.
7. **Existing shared token**: Works unchanged with or without a token store.
8. **Attribution**: Service logs record request label without token value; started jobs can be tied to the label.
9. **Damaged/unsafe store (negative)**: Corrupt file, loose permissions, symlink, or wrong owner -> per-person tokens refused with `401`, shared token unaffected, operator sees secret-free warning in service log.
10. **Remote not yet updated (negative)**: Controller refuses clearly, naming the need to update the remote; no token reported created.
11. **Malformed credentials (negative)**: Wrong scheme, empty value, or non-ASCII header bytes -> `401`, never `5xx`.

### Acceptance Outcomes
- New token authenticates on all covered routes within one request, with no restart.
- Revoked, expired, and unknown tokens produce identical `401` status and body on every covered route.
- No written file contains a raw token; store file is mode `0600`; `personal` secrets file is untouched.
- Raw token appears only in the single create command output.
- Without a token store, shared token behavior is unchanged.
- Malformed credentials always return `401`, never `5xx`.
- One log record per authenticated request naming label or shared token, with no token value.
- Owner receives ranked host-access paths, exact SSH-only flow list, MCP setup docs, and plain capability disclosure.

## 4. Open Readiness Review Findings (`REOPEN`, not yet applied)

### Owner Decisions Needed Before Spec/Implementation
1. **Who may list and revoke**, and what happens when the SSH user differs from the systemd user-unit service account (which owns `$SANDBOX_HOME`).
2. **Whether per-person tokens cover `/diagnostics`** (including process details — implied by "every route the middleware covers", needs explicit confirmation).
3. **Store unavailability after startup and create/revoke races** against in-flight or concurrent authentication requests.

### PRD Wording / Boundary Fixes Needed
- Define observable boundaries for "raw token appears once" and "no file contains a raw token" (stdout, stderr, service logs, etc.).
- Make request and job attribution measurable (one log event per request; behavior when job attribution is unavailable).
- Clarify unsafe-store handling and require a secret-free operator warning.
- State no-token-store compatibility explicitly as a verified outcome.
- Add negative scenario for presenting a valid per-person token to an un-updated service.
- Separate implementation details (constant-time scan, mode `0600`, store path) into spec/design rather than PRD requirements.

## 5. Security Trace: Paths from Token to Host Access (Partial, Read-Only)

Default MCP groups (`DEFAULT_MCP_GROUPS` in `mcp/wp-server/tools/manifest.py`): `instances`, `domains`, `runtime`, `jobs`, `wp`, `net`, `data`, `fs`, `context`, `resources`, `feedback`, `sync`, `owned_storage`, `delivery`. Not loaded by default: `mail`, `cache`, `abilities`, `skills`, `debug`, `e2e`, `ci`, `asyncjobs`, `secrets`, `plugin_check`, `remote`, `hermes`, `recovery`.

Key: `(a)` SSH session/tunnel, `(b)` host code execution, `(c)` SSH key read or `authorized_keys` write, `(d)` operator token / env file / remote registry read, `(e)` use of stored SSH credentials against other remotes.

| Rank | Path | Yields | Basis / Certainty |
| --- | --- | --- | --- |
| 1 | `job_start`, `job_matrix`, `job_retry` + `job_output` / artifacts | (b); (a), (c), (d) via arbitrary host commands | Host-job argv capability confirmed in `tools/jobs.py`; onward effects reasoned. **Critical security-review disclosure**: running as the service user can read `~/.ssh`, service env file, and token store, or mint tokens. "No SSH" holds only for purpose-built features, not against a determined holder. |
| 2 | `instance_exec` | (b); possibly (c), (d) | Container argv (`sh -lc` allowed); host escape not established. |
| 3 | `ensure_instance`, `apply_config` | (b); possibly (c), (d) | Caller-chosen `project_dir` / mounts; likely container-to-host path, not proved. |
| 4 | `wp_exec`, `wp_cli`, `run_tests`, `wp_cli_async` | (b) | Container/CLI execution on selected instance. |
| 5 | `resource_cleanup_apply`, `/resources` | (b), limited | Fixed contract, no arbitrary argv. |
| 6 | `/wp-cli` | (b), limited | Fixed `sb wp --local` on deployed project. |
| 7 | `remote_deploy` | (e) if `remote` group enabled | Uses registered SSH credentials; group disabled by default. |
| 8 | `fs_read`, `fs_write`, `fs_list`, `tail_log` | (c), (d) only if path escapes instance | Symlink containment not yet audited. |
| 9 | `/diagnostics?processes=1` | Process/container metadata only | Fixed `ps` and `docker stats`. |

Untraced items remaining for resume: `fs` symlink containment, `project_dir`/Compose mount filtering, whether the service user has `sudo`/docker-group root equivalence, end-to-end subprocess redaction, and any non-default enabled MCP groups.

## 6. Flows Requiring SSH (Known So Far)

Token holders work through an MCP client against existing server workspaces; source upload cannot occur without SSH.
- **Not usable by token holders today**: `sb` CLI (`sb remote add` requires SSH; `provision` writes `control_url`/`bearer_token`).
- **SSH-only in `sb` CLI**: `RemoteJobTransport` (`job-*`, declared test plan), `ci --remote`, `e2e --remote`, source upload (`deploy_exact_working_tree` git push + dirty tar over SSH), `workspace --remote`, `recovery --remote`, `remote provision|ssh|service cleanup-broker`, `hermes repo auth github`, `host apply|status|diagnose|logs|login-url|sync|recover|image`.
- **HTTPS with control URL + bearer**: `wp --remote`, `resources --remote` (and host disk-free read prefers HTTPS with SSH fallback).

## 7. What Tailscale May Change

- Tailscale control mode (`transport: tailscale`, `sb remote provision --control https|tailscale`) supersedes the public-internet assumption (`https://sandbox.xspeedcdn.online`).
- Token holders would need tailnet membership; confirm Tailscale SSH / ACLs do not grant an SSH path that contradicts the "no SSH" rule.
- Even on a tailnet, per-person tokens may still be wanted for per-person attribution and independent revocation.
- Rank 1 (host access via `job_start`) is unchanged by transport.

## 8. Unvalidated Design Notes & Security-Review List

### Design Notes (Proposals Only)
- Store under `$SANDBOX_HOME/runtime/remote-tokens/` via `sandbox.core._paths.BASE`; reuse owner-only atomic replace + `flock`; refuse symlinks, loose modes, wrong owner.
- 256-bit random token, SHA-256 hash; `hmac.compare_digest` on bytes (avoid `TypeError` on non-ASCII strings -> `500`); scan all entries without early exit; re-read on each request.
- Prefix `sbt-<hex>` (avoid `_`, which is outside `_BEARER` character class in `sandbox/services/redaction.py`).
- Proposed CLI: `sb remote token create|list|revoke` with `--person` (not `--label`), requiring `--local` or remote name; controller runs remote `sb` over SSH so raw token travels on stdout only, never argv.
- Job attribution: log `job_id` + label beside the job ledger rather than altering shape-fingerprinted `sandbox/jobs/models.py`.
- Verify MCP task `contextvar` propagation and uvicorn INFO log handler before implementing attribution.
- No MCP tool may mint tokens.

### Security-Review Items (Mandatory Gate Before Any Merge/Deploy)
1. Owner's chosen scope (`job_start` / `instance_exec` open -> likely host/root access).
2. Fail-closed per-person store with shared token still allowed on unsafe/corrupt store.
3. Unsalted SHA-256 justified by 256-bit token entropy.
4. No failed-auth rate limiting planned.
5. Token store and service env file are readable by any host job running as the service user.
