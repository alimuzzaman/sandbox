# Sandbox Agent-Efficiency Master Plan

**Date:** 2026-12-06  
**Baseline:** `latest` at `63a0dd42e` (includes `748285b72` B-tree job-registry evidence reader)  
**Goal:** Cut agent Sandbox operations from 5–15 exploratory/retry turns down to **1 CLI call** for help/discovery, inventory/links, fast-lane exec, and safe teardown — and **1 submit + 1 resumable observe** for long-running stack applies — without breaking Sandbox's fail-closed security, ownership, or delivery invariants.

---

## Evidence Summary

- **Feedback ledger (`$SANDBOX_HOME/runtime/feedback/`):** 1,777 total records; **1,119 untriaged** since `2026-08-31` (`698` bug, `328` usability, `43` incident, `35` idea); **183** in the last 14 days.
- **Top recurring friction drivers:** flat mega-parsers (`host` = 121 flags / 324-line `--help` for every subcommand; 91/97 top-level commands flat), cwd-coupled remote reads (`host status --all`, `host stack list` triggering source staging), double-hop outer→child `server-cli` jobs with unbounded `--wait` hitting 10-min agent tool timeouts, collapsed error codes (`server_target_selection.py` 25 bare `_refuse()` sites), raw Python tracebacks (non-git `--project-dir`, SSH home timeouts, `.cli-venv` race), global `state.lock` stalls during unrelated applies, and 14 banned `speckit-*` skills + stale `AGENTS.md`/`CLAUDE.md` rules polluting every agent session.
- **Reviews incorporated:** Grounded by Hydrogen codebase/feedback/Spec-Kit audits, independently grilled by Opus (`claude-opus-5-5`, high) and Sol (`gpt-6.2-sol`, high), and aligned with Lenzora's Spec Kit retirement (`3aad0c1f29` + `7148766731`).

---

## Delivery & Governance Rules

- **Retire Spec Kit (Phase 0):** Routine fixes ship directly with focused tests and repository gates. Significant architectural, protocol, lock, or scheduler changes add or update a **1-file decision record** in `docs/decisions/NNNN-<topic>.md` (with `paths:` YAML frontmatter covering **WHY**, hard constraints, rejected alternatives, and do-not-break invariants) and receive an independent review before merge.
- **Split by execution boundary:**
  - **Client-only (Phases 0–1):** ships anytime, zero server migration, delivers ~70% of total turn reduction.
  - **Server-side (Phases 2–4):** tolerant-reader first → `sb remote service migrate` on `xspeed-dev` → tested against pinned old controllers; avoid `CONTROL_PROTOCOL_SPOKEN` bumps unless wire shapes truly break.

---

## Phase 0 — Retire Spec Kit, Measure Baseline & Lock Turn Budgets (Client-Only · Small)

*Clear governance conflict and prompt bloat first; use real error-code data before touching locks/scheduler.*

1. **Retire Spec Kit & adopt 1-file decisions (Lenzora pattern):**
   - Delete `.specify/` (39 files) and all `speckit-*` directories under `.agents/skills/` (14), `.claude/skills/` (14), and `skills/` (14).
   - **Freeze `specs/` as read-only historical/contract archive** (do NOT delete: `tests/test_credential_broker_controller_authority_contract.py`, `tests/test_redaction_parity.py`, and `tests/test_spec003_interface_docs.py` read `specs/` at runtime).
   - Add `docs/decisions/README.md` with the 1-file `NNNN-<topic>.md` template (`paths:` YAML frontmatter, Scope/Non-Goals, Hard Constraints, Decisions & Rejected Alternatives, Invariants/Traps, Pointers, Decision Log).
   - Update `AGENTS.md` and `CLAUDE.md`: remove `<!-- SPECKIT START -->` stale footers (`specs/054`, `specs/081`) and replace the Spec Kit clause with the `docs/decisions/` + `docs/plans/` + independent-review rule.
   - Clean up Spec Kit references in code/tests: delete `tests/test_speckit_refine.py` and `tests/test_speckit_feature_selection.py`; remove dead `_bootstrap_lenzora_speckit()` and `"speckit-refine"` markers in `sandbox/core/_hermes.py`, `sandbox/hermes/cron-catalog.json:53`, and `tests/test_hermes.py`; clean obsolete `speckit-*` archive-exclusion lists/tests in `sandbox/commands/remote.py:40-41`, `scripts/make-release.sh:59-85`, `tests/test_remote.py:2198`, and `tests/test_owned_storage_packaging.py:41-42`.
2. **Add `sb feedback digest [--since 14d] [--json]`:**
   - Extend `sandbox/commands/feedback.py` and `sandbox/feedback/service.py:931` to cluster untriaged feedback by normalized error code + command + rolling 14d vs total counts.
   - Produce an error-code histogram of failed local `host apply` records and phase timings for `host exec` (selection vs admission vs queue vs execution) to verify Phases 3–4 priorities.
3. **Lock turn-budget acceptance tests on existing commands (`tests/`, using `run_test_process` + `synthetic_environment`):**
   - **Help budget:** `sb host stack down --help` (and `remote`, `resources`, `workspace`, `instance`) ≤ 30 lines, subcommand-only flags + 1 usage example.
   - **Inventory budget:** 1 call (`sb host stack list --remote <R> [--name <slug>] --json`) from any directory with no cwd `sandbox.hosting.yml` or source staging, returning URLs, panel URL, expiry, and `delete_cmd`.
   - **Deploy/Observe budget:** 1 submit + 1 observe after completion for a healthy long apply (0 blind replays, 0 lost receipts on timeout, parent→child linked via `child_jobs`).
   - **Security regression:** `sandbox/application/command_selection.py` continues denying `secrets reveal`, `secrets run`, and `host exec` via `selected_invocation`.

---

## Phase 1 — Client-Only Turn Killers (~70% of Turn Savings · Medium)

*Ships without server migration or protocol bumps.*

1. **Per-action leaf `--help` filter (keep flat parser grammar intact):**
   - Keep `sandbox/cli.py:1141` flat grammar so `host --remote R stack down`, `host stack --remote=R down`, `host stack down --remote R`, cross-revision remote parsing, and `command_selection.py:36-80` deny-lists never break.
   - Add a filtered leaf `--help` formatter backed by an `action -> flags` table (parity-tested against existing action-flag validation) for `host`, `remote`, `resources`, `workspace`, `instance`, `hermes`, `feedback`, `delivery`, and `recovery`.
   - Add `sb guide --search <keyword>` (`sandbox/commands/runtime.py:1088`), update `guide` to lead with joined-remote & stack workflows, and compress `.agents/skills/sandbox-cli/SKILL.md` from 1,164 lines to a ≤150-line quick-reference card (keeping `tests/test_skill_mirrors.py` green).
2. **Source-independent, enriched inventory on existing commands (no new top-level verb sprawl):**
   - Make `sb host stack list --remote <R> [--name <slug>] --json` (`sandbox/commands/host_stack.py:1084`, `sandbox/hosting/server_cli_dispatch.py:336`) a bounded, source-independent owner read that never triggers cwd git source staging.
   - Enrich each stack/target entry with live URLs, Sandbox panel URL, expiry/lifetime, compose project, and exact copy-pasteable `delete_cmd`, `login_cmd`, and `exec_cmd` (preserving backwards-compatible JSON keys, `unknown`, and truncation flags).
   - Give `sb host status --remote <R> --all` (`sandbox/commands/hosting.py:9647`) a clean source-independent path or direct pointer instead of failing with `missing sandbox.hosting.yml`.
   - Add `--dry-run` parity on existing delete verbs where missing (e.g. `instance delete`).
3. **Acceptance-first, bounded, resumable observation for `host stack up`, `host apply`, and `job-start`:**
   - Keep detached submission as default with a caller-known `request_id` established before transport.
   - Replace unbounded `--wait` (`sandbox/commands/jobs_runtime.py:580`, which blocks past 10-min Bash timeouts and prints `job_id` only after exit) with a bounded observation budget (`--wait-timeout`, single JSON document on `--json`):
     - Emit the accepted receipt immediately.
     - On budget expiry, return `{status: "pending", job_id, request_id, resume_cmd}` with a distinct exit code.
     - Retry transient read blips within budget; distinguish `observation_unavailable` (accepted, read failed) from `acceptance_unknown` (admission unproven).
   - Add one resumable observation call (`sb job-wait <job_id|request_id> --remote <R> [--max-seconds N]`) using the owner's bounded read projection and the retained `child_jobs` relation (validating expected child request, target, and source — not scraping stdout) to return parent + child + delivery evidence + URLs in 1 call.
4. **Fix raw tracebacks, `.cli-venv` race, wrong remedies & CLI paper cuts:**
   - Catch non-git `--project-dir` `RuntimeError` in `sandbox/transports/remote_jobs.py:726` → structured `source_not_git_checkout` naming the supplied path (never `/Users/alim`).
   - Catch `RemoteHomeResolutionTimeout` (`sandbox/core/_remote.py:1545`) and SSH timeouts in `job-start`/`job-status`/`job-output` → structured retryable JSON (keep home cache invocation-scoped until keyed on registration generation/identity).
   - Serialize `.cli-venv` creation, `ensurepip`, `pip install`, and stamp publication in `sandbox/core/_config.py:64-135` using `fcntl.flock` + atomic staging.
   - Verify remote typed-code propagation on `job-cancel` (`sandbox/commands/jobs_runtime.py:864`) so cancelling terminal jobs never wraps as `remote_job_transport_error`.
   - Fix `sandbox/commands/hosting.py:9762-9764` blind `"./sb remote up"` advice to use `refusal.remedies_for`; expose auto-update state in `--json` envelopes and quiet `not on origin/main` noise (`sandbox/controller_update/engine.py:236`) when protocol-compatible.
   - Fix `job-start --source-commit` ignored on dirty working trees, duplicate `--key`/`--destination` on `secrets run` (documenting repeatable `--secret KEY=DEST`), and surface the 4,096-char limit on `remote ssh` refusals (`sandbox/commands/remote.py:303`).
5. **Plan/apply read-only parity & display label:**
   - Share read-only preflight checks (`wildcard_name_ineligible`, slug validation) between `host stack up --plan` and `apply` (rerunning them under apply authority).
   - Carry a validated display label using the existing `--here` precedent (`sandbox/hosting/server_cli_here.py:243`), never trusting spoofable `git user.name` as ownership authority.

---

## Phase 2 — Server Diagnostics, Redaction, Contention & `748285b72` Hardening (Server Tolerant · Medium)

*Requires `sb remote service migrate` on `xspeed-dev`; keeps wire `code` stable so old controllers remain compatible.*

1. **Harden the newly merged B-tree evidence reader (`748285b72`):**
   - Replace raw `os.pread` in final page verification (`sandbox/jobs/_trace_snapshot.py:322`) with looped `_read(...)` so partial POSIX reads on large pages cannot falsely fail admission; re-verify base header bytes `0..99` when page 1 comes from WAL.
   - Tighten B-tree bounds/cycle checks in `sandbox/jobs/_trace_snapshot.py`: require `cell + 4 <= pages.usable` before reading 4-byte child pointers (`L360,447,466,491`), add a visited-page set + `_require(following == 0)` in `_payload()` (`L379-384`), and move `_require(offset + width <= len(payload))` before slicing/decoding in `_record()` (`L400-418`).
   - Add targeted unit tests for `hosting.py:9765-9768` (`recovery_job_evidence_unavailable` output), overflow cycles, and partial `pread`; track live WAL size so a stalled checkpoint never hits the 256 MiB `WAL_BYTES` cap silently.
2. **Add bounded `reason` sub-field to closed error contracts (keep outer `code` stable):**
   - Split the 25 bare `_refuse()` sites in `sandbox/hosting/server_target_selection.py:195-334` into bounded `reason` enum values (`compose_file_drift` + safe relative locator, `lifetime_record_missing`, `summary_missing`, `container_label_mismatch`) propagated cleanly through `sandbox/application/server_cli_exec.py:38-45,210` without breaking old controllers or echoing remote paths/contents.
3. **Fix redaction UX without weakening secret protection:**
   - Keep `argv_contains_credentials` (`sandbox/services/redaction.py:211`) fail-closed; report only the matched rule class (`assignment`, `bearer`, `url_userinfo`, never the triggering text) and recommend stdin/file/secret-ref.
   - Fix `[REDACTION_FAILED]` dropping long non-secret Vitest/build lines (`sandbox/services/redaction.py:295`, `max_pending_bytes = 65_536`) via safe whitespace/length boundary flushing, verified with synthetic credentials split across chunk boundaries.
4. **Fix real contention & Git push races:**
   - Split `workspace_materialization_busy` (`sandbox/workspaces/checkout.py:452,526`, `sandbox/application/workspace_service.py:794`) by finite cause + verified holder `operation_id` when present; wait within a short budget only for proven pre-acceptance transient conflicts instead of returning `remote_job_transport_error`.
   - Fix `push_commits()` `cannot lock ref` races (`sandbox/core/_remote.py:2406-2494`) by reusing the immutable SHA-ref path where branch semantics permit and adding bounded retry on ref-lock collision.

---

## Phase 3 — Eliminate Apply/Teardown Global `state.lock` Stalls (Server Migrate · Large)

*Add `docs/decisions/0001-hosting-state-lock-reservation.md` before implementation; builds on spec 060 per-target state & locks.*

1. **Reserve-then-release on `RecoveryRepository.state_lock`:**
   - Prerequisites: finish converting remaining remotes to spec 060 per-target state files (`sandbox/hosting/state_partition/layout.py:279-302`) and stop `persist()` from rewriting unchanged legacy `hosts.json`.
   - Under brief global `state_lock` (`sandbox/hosting/recovery/repository.py:348-397`): allocate loopback port, hostname ownership, and coverage claims; persist durable `pending` reservation; release `state_lock`.
   - During long compose/health/DNS/front-door effects (`sandbox/commands/hosting.py:9955-10096`): hold only the existing per-target lock (`target_mutation_port("apply")`) and perform fresh per-target read-and-patch / generation-checked commits (never writing back stale whole `state`).
   - Under brief global `state_lock`: commit or drop the reservation.
   - Result: `host destroy` (`sandbox/hosting/destroy.py:705-784`) on stack A no longer blocks 10 minutes behind an apply on stack B.

---

## Phase 4 — Reserved Fast-Lane Exec, Tolerant WP Reader & Safe Pre-Effect Claim Release (Server First → Client · Medium)

*Gated on Phase 0 telemetry confirming queue starvation / skew frequency; add `docs/decisions/0002-fast-lane-exec-and-tolerant-wp.md` before implementation.*

1. **Reserved short-exec slot in `JobScheduler` (`sandbox/jobs/scheduler.py:272-318`, `sandbox/application/server_cli_exec.py:236-275`):**
   - Add 1–2 reserved slots beyond `max_parallel` strictly for `server-exec` with an admission-enforced deadline cap (≤120s, never trusted from caller).
   - Skips `older_candidate` FIFO wait only; still enforces `min_free_memory_mb`/`min_free_disk_mb` floors and `exec_reaper.claim_instance`, and is never borrowable by nested jobs.
   - Add `sb wp --remote <R> --stack <slug> -- <wp args>` routing through `host exec` once fast-lane is live.
2. **Tolerant remote-WP revision reader (no protocol bump):**
   - Keep exact-revision checks in `sandbox/resources/host_memory/remote.py` and `sandbox/resources/cleanup_routine/host.py` untouched (they bind plan-to-apply identity).
   - Update remote-WP server handler (`sandbox/core/_remote.py:3501-3527`) first to accept either exact revision or compatible `CONTROL_PROTOCOL_SPOKEN`, migrate `xspeed-dev`, then switch clients later.
3. **Strict pre-effect port/claim release (Spec 054 compliant):**
   - Release an exact fresh port claim (`sandbox/commands/host_stack.py:938-947`, `sandbox/commands/hosting.py:6544`) **only** on authoritative proof of pre-effect refusal (`refused` before acceptance, or delivery record proving `effects_started: False` and unchanged ownership).
   - Never release on `acceptance_unknown` or fenced targets.

---

## Explicitly Cut / Deferred

- **Cut `sb rm` (unified batch delete):** high blast radius against spec 090 keep-set & shared image custody; `delete_cmd` in list output + `--dry-run` on existing verbs delivers ~90% of the benefit safely.
- **Cut new `sb ls`, `sb find`, and `sb host stack info` verbs:** enrich `sb host stack list --remote <R> [--name <slug>] --json` instead of adding 3 more names to 97 commands.
- **Cut flat→nested argparse grammar rewrite:** leaf `--help` filter gets the full turn savings without risking `command_selection.py` security denials or breaking legacy flag order.
- **Defer** `--re-lay` single-service env update, template readiness hooks, Docker dev-pool rerouting, 97-command help regrouping, and local `cli-metrics.jsonl` until Phases 0–2 prove they remain top turn-burners.
