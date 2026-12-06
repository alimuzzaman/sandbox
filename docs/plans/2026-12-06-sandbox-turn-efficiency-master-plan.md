# Sandbox Agent-Efficiency Master Plan

- **Date:** 2026-12-06
- **Baseline:** `latest` at `63a0dd42e` (includes `748285b72` B-tree job-registry evidence reader)
- **Active Branch:** `t3/audit-agent-turn-efficiency`
- **Goal:** Cut agent Sandbox operations from 5–15 exploratory/retry turns down to **1 CLI call** for help/discovery, inventory/links, fast-lane exec, and safe teardown — and **1 submit + 1 resumable observe** for long-running stack applies — while preserving Sandbox's fail-closed security, ownership, keep-set, and Spec 054 delivery invariants.

---

## 1. Target Turn Budgets & Progress Tracker

| Workflow | Current Cost (Observed) | Target Budget | Enforced By |
| :--- | :--- | :--- | :--- |
| Subcommand `--help` lookup | 3–5 turns (324-line / 111-flag wall + `rg docs/`) | **1 call** (`<= 30` lines, leaf flags + example) | Tasks `0.4`, `1.1`, `1.2` |
| Remote inventory / find stack / get panel URL | 4–6 turns (`remote list`, failed `host status`, `hosts.json`, `rg`) | **1 call** (`sb host stack list --remote <R> [--name <slug>] --json`) | Tasks `0.4`, `1.3` |
| Stack create / apply (`host stack up`) | 6–12 turns (submit outer -> poll -> scrape child -> poll child -> timeout/retry) | **1 submit + 1 observe** (bounded `--wait-timeout` + `sb job-wait`) | Tasks `0.4`, `1.4`, `1.6` |
| Service inspection / WP-CLI during heavy CI | 3–10 turns (50-min queue starvation or `remote ssh ... docker exec`) | **1 call** (`sb host exec` / `sb wp --remote <R> --stack <slug>`) | Tasks `0.3`, `2.2`, `4.1` |
| Safe stack / target teardown | 4–10 turns (verb confusion, sequential dry runs, 10-min `state.lock` stall) | **1 dry-run + 1 `--confirm`** via `delete_cmd` from inventory | Tasks `1.3`, `3.1`, `3.2` |
| Session prompt & governance overhead | 14 banned `speckit-*` skills + contradictory `AGENTS.md` rules | **0 Spec Kit skills** + 1-file `docs/decisions/` + `<= 150`-line `SKILL.md` | Tasks `0.1`, `0.2`, `1.2` |

---

## 2. Architecture, Rollout & Governance Rules

- **Governance (after Task 0.1):** Spec Kit is retired. Routine fixes ship directly on feature branches with focused tests and repository gates. Significant architectural, protocol, lock, or scheduler changes (Phases 3–4) land with a **1-file decision record** in `docs/decisions/NNNN-<topic>.md` (with `paths:` YAML frontmatter covering **WHY**, hard constraints, rejected alternatives, and do-not-break invariants) plus an independent read-only review before merge.
- **Execution order (`AGENTS.md`):** Finish agreed implementation across affected files before writing/running tests; exercise real CLI/runtime workflows; then write focused regressions using `tests.subprocess_support.run_test_process` + `synthetic_environment`.
- **Rollout by execution boundary:**
  - **Client-only (Phases 0–1):** Zero server changes, zero protocol bumps, ships immediately, captures ~70% of total turn savings.
  - **Server-tolerant (Phase 2):** Server keeps outer `code` stable and adds backwards-compatible fields (`reason`); deploy via `sb remote service migrate` on `xspeed-dev` and verify against a pinned older controller.
  - **Server-state / scheduler (Phases 3–4):** Server migrates first, proven against pinned old clients, then client switches. Avoid `CONTROL_PROTOCOL_SPOKEN` bumps unless wire shapes truly break.

### Dependency & Parallelism Graph

```text
Phase 0 (Client-only)
  [0.1 Retire Spec Kit docs/skills] ──> [0.2 Clean Spec Kit code/tests]
  [0.3 sb feedback digest + baseline histogram]  (parallel with 0.1/0.2)
  [0.4 Turn-budget & security acceptance harness] (after 0.1/0.2)
         │
         ▼
Phase 1 (Client-only, ~70% of turn savings — 6 parallelizable tracks on disjoint files)
  [1.1 Leaf --help filter] ──> [1.2 guide --search + SKILL.md compression]
  [1.3 Enriched source-independent stack list + host status + delete --dry-run]
  [1.4 Acceptance-first bounded wait + resumable sb job-wait]
  [1.5 Traceback elimination + .cli-venv flock + job-cancel code propagation]
  [1.6 Wrong remedies + auto-update JSON + dirty --source-commit + plan/apply parity]
         │
         ▼
Phase 2 (Server-tolerant — requires migrate on xspeed-dev)
  [2.1 Harden 748285b72 B-tree evidence reader]
  [2.2 Bounded reason enum on server_target_selection & server_cli_exec]
  [2.3 Redaction rule-class hints + StreamingRedactor boundary flush]
  [2.4 workspace_materialization_busy cause/holder + push_commits ref-lock retry]
         │
         ▼
Phase 3 (Server migrate — gated by docs/decisions/0001 + independent review)
  [3.1 Decision 0001 + finish spec 060 per-target state & stop unchanged legacy writes]
         └──> [3.2 Reserve-then-release on RecoveryRepository.state_lock]
         │
         ▼
Phase 4 (Server first -> Client — gated by Task 0.3 telemetry + docs/decisions/0002)
  [4.1 Decision 0002 + reserved server-exec fast-lane slots + sb wp --remote --stack]
  [4.2 Tolerant remote-WP revision reader (no protocol bump)]
  [4.3 Strict pre-effect-only port claim release (Spec 054 compliant)]
```

---

## 3. Phase 0 — Retire Spec Kit, Measure Baseline & Lock Turn Budgets (Client-Only · S)

### Task 0.1 — Retire Spec Kit Tooling & Adopt 1-File Decision Records
- **Boundary:** Client/repo-only · **Depends on:** none · **Parallel with:** `0.3`
- **Scope & Files:**
  - Delete `.specify/` (39 files, 3,618 lines).
  - Delete all 14 `speckit-*` skill directories across `.agents/skills/`, `.claude/skills/`, and `skills/` (42 dirs, 38 `SKILL.md` files, 8,034 lines).
  - Keep `specs/` **frozen read-only** as historical reference and contract archive (3 live tests read `specs/003`, `specs/041`, `specs/045` at runtime).
  - Create `docs/decisions/README.md` with Lenzora's 1-file `NNNN-<topic>.md` template (`id`, `status`, `updated`, `paths:` YAML frontmatter; Scope/Non-Goals, Hard Constraints, Decisions & Rejected Alternatives, Invariants/Traps, Pointers, Decision Log).
  - Update `AGENTS.md` (lines 86, 223–227) and `CLAUDE.md` (lines 46, 235–239): remove stale `<!-- SPECKIT START -->` blocks (`specs/054`, `specs/081`) and replace the Spec Kit rule with the `docs/decisions/` + `docs/plans/` + independent-review policy.
- **Invariants:** Do not delete or mutate anything under `specs/`. Keep `tests/test_skill_mirrors.py` passing (`bug-repro`, `fix`, `sandbox-cli`, `snapshot`, `wp-debug`, `wp-pilot`).
- **Acceptance:**
  - `ls .specify 2>&1` fails; `find .agents/skills .claude/skills skills -name 'speckit-*'` returns empty.
  - `tests/test_skill_mirrors.py`, `tests/test_credential_broker_controller_authority_contract.py`, `tests/test_redaction_parity.py`, `tests/test_spec003_interface_docs.py` all pass.

### Task 0.2 — Remove Dead Spec Kit Code & Test References
- **Boundary:** Client/repo-only · **Depends on:** `0.1`
- **Scope & Files:**
  - Delete `tests/test_speckit_refine.py` and `tests/test_speckit_feature_selection.py`.
  - Remove dead `_bootstrap_lenzora_speckit()`, `_LENZORA_SPECKIT_SKILLS`, and `"speckit-refine"` marker in `sandbox/core/_hermes.py` (`L61,80-82,2108-2129,2172`), `sandbox/hermes/cron-catalog.json:53`, and `tests/test_hermes.py` (`L544-554,2838`).
  - Clean obsolete `speckit-*` archive-exclusion entries/assertions in `sandbox/commands/remote.py:40-41`, `scripts/make-release.sh:59-85`, `tests/test_remote.py:2198-2199`, and `tests/test_owned_storage_packaging.py:41-42`.
- **Invariants:** Preserve `scripts/make-release.sh` FR-009 pruning behavior for any remaining non-runtime dev files; do not touch non-functional dummy test strings in `tests/test_resource_reclaim_policy.py` unless cleaning names safely.
- **Acceptance:**
  - `tests/test_hermes.py`, `tests/test_remote.py`, `tests/test_owned_storage_packaging.py` pass.
  - `grep -rn "speckit\|\.specify" sandbox/ scripts/ tests/ .agents/ .claude/ AGENTS.md CLAUDE.md` returns only historical comments/dummy names or retirement notes.

### Task 0.3 — Implement `sb feedback digest` & Capture Quantitative Baseline
- **Boundary:** Client-only · **Depends on:** none · **Parallel with:** `0.1`, `0.2`
- **Scope & Files:**
  - `sandbox/commands/feedback.py` & `sandbox/feedback/service.py:931-983`: add `digest` action supporting `--since <window>` (default `14d` or `all`), `--remote`, `--category`, `--limit`, and `--json`.
  - Cluster untriaged/open feedback records by normalized `(error_code_or_theme, command)` showing: total count, rolling-window count, latest timestamp, highest severity, and up to 3 sample feedback IDs (redacted/secret-free).
  - Run a one-time baseline report (saved in `docs/plans/` or attached to the phase report) covering:
    1. Top 15 deduplicated feedback clusters from the 1,119 post-`2026-08-31` records.
    2. Error-code histogram of the 173 failed local `host apply` records in `$SANDBOX_HOME/runtime/jobs/registry.sqlite3`.
    3. Phase-latency breakdown of `host exec` (target selection vs admission vs FIFO queue wait vs command execution) to confirm whether Phase 4.1 fast-lane slots are empirically warranted.
- **Invariants:** Read-only over `$SANDBOX_HOME/runtime/feedback/`; never echo raw secrets or untrusted feedback text as instructions; preserve existing `sb feedback counts/list/show` JSON shapes.
- **Acceptance:**
  - `./sb feedback digest --since 14d --json` exits 0 in `<2s` on the 1,777-file local ledger.
  - Unit tests in `tests/test_feedback.py` verify clustering, window filtering, and empty-ledger behavior.

### Task 0.4 — Add Turn-Budget & Security-Boundary Acceptance Harness
- **Boundary:** Client-only · **Depends on:** `0.1`, `0.2`
- **Scope & Files:**
  - Create `tests/test_turn_efficiency_budgets.py` using `tests.subprocess_support.run_test_process` and `synthetic_environment`.
  - Gate **existing** commands only (no permanently red tests for unbuilt verbs):
    - Security baseline: `sandbox/application/command_selection.py` rejects `secrets reveal`, `secrets run`, and `host exec` through `selected_invocation` for all accepted flag orderings.
    - Help-budget assertions (marked to tighten as Task `1.1` lands: `<= 30` lines for leaf `--help`).
    - Inventory-budget assertions (1 call, exit 0, no cwd `sandbox.hosting.yml` required, valid JSON with expected fields as Task `1.3` lands).
    - Deploy/observe assertions (accepted `job_id` emitted on timeout, zero duplicate submissions on resume, parent->child verified via `child_jobs` as Task `1.4` lands).
- **Acceptance:** `tests/test_turn_efficiency_budgets.py` passes via `.cli-venv/bin/python -m unittest`.

---

## 4. Phase 1 — Client-Only Turn Killers (~70% of Turn Savings · M)

*All tasks in Phase 1 run on the controller/client only, require no server migrate, and can execute in parallel on disjoint files.*

### Task 1.1 — Per-Action Leaf `--help` Filter (Preserving Flat Parser Grammar)
- **Boundary:** Client-only · **Depends on:** `0.4` · **Parallel with:** `1.3`, `1.4`, `1.5`, `1.6`
- **Scope & Files:**
  - `sandbox/cli.py` (`L944`, `L1141`, `L1384`, `L1487`), `sandbox/commands/resources.py:327`, `sandbox/commands/workspaces.py:13`, `sandbox/commands/feedback.py:12`, `sandbox/commands/delivery.py:21`, `sandbox/commands/recovery.py:15`.
  - Add a shared leaf-help formatter helper (e.g. `sandbox/cli_help.py`) wired into `-h`/`--help` handling before argparse prints the flat mega-wall:
    - Detects `<cmd> <action> [<sub>] --help` (and `<cmd> --remote R <action> --help`).
    - Filters displayed flags using an explicit `action -> allowed_flags` table + prints a 1-line usage summary and 1 concrete example.
    - Keep `--help-all` escape hatch to print the full flat parser if ever needed.
  - Cover all 9 mega-parsers in priority order: `host` (121 args), `hermes` (50), `remote` (46), `resources` (39), `workspace` (34), `feedback` (30), `delivery` (24), `recovery` (23), `instance` (11).
- **Invariants (Opus & Sol Critical Check):**
  - **Do NOT rewrite the flat `argparse` grammar into nested subparsers.** All three flag placements (`host --remote R stack down`, `host stack --remote=R down`, `host stack down --remote R`), global abbreviations, `--` passthrough, and `args.action` / `args.image_action` namespaces MUST remain identical so `command_selection.py` deny-lists and cross-revision remote parsing never break.
  - Parity test: assert the `host` help filter table stays in sync with the existing "refused for other host actions" validation in `sandbox/commands/hosting.py`.
- **Acceptance:**
  - `./sb host stack down --help`, `./sb host stack list --help`, `./sb host exec --help`, `./sb host destroy --help`, `./sb remote list --help`, `./sb resources routine --help`, `./sb workspace list --help`, `./sb instance delete --help` each print `<= 30` lines showing only relevant flags + example.
  - All 3 flag-order permutations pass in tests; `tests/test_architecture_boundaries.py` (`len(COMMANDS) == 97`) stays green.

### Task 1.2 — Intent Search in `sb guide` & Compress `SKILL.md`
- **Boundary:** Client-only · **Depends on:** `1.1`, `0.1`
- **Scope & Files:**
  - `sandbox/commands/runtime.py:1088-1155`: add `--search <keyword>` to `sb guide` returning matching canonical commands + 1-line recipes (e.g. `./sb guide --search delete`, `./sb guide --search stack`, `./sb guide --search exec`).
  - Reorder default `sb guide` output to group top commands by intent (Discover/Inventory, Local Dev, Remote Jobs, Hosted Stacks, Exec/Debug, Teardown) and include joined-remote stack & resumable-wait recipes.
  - Compress `.agents/skills/sandbox-cli/SKILL.md` (and mirrored copies in `.claude/skills/sandbox-cli/SKILL.md` and `skills/sandbox-cli/SKILL.md`) from **1,164 lines down to `<= 150` lines** of high-signal 1-call recipes, linking deep docs under `docs/` for rare edge cases.
- **Invariants:** Keep `tests/test_skill_mirrors.py` 100% green; keep `README.md` / `AGENTS.md` aligned.
- **Acceptance:**
  - `wc -l .agents/skills/sandbox-cli/SKILL.md` is `<= 150`.
  - `./sb guide --search stack` returns exact 1-call stack list/up/down/exec recipes.
  - `tests/test_skill_mirrors.py` passes.

### Task 1.3 — Source-Independent, Enriched Inventory & Teardown `--dry-run` Parity
- **Boundary:** Client-only (read-only over existing remote projections) · **Depends on:** `0.4` · **Parallel with:** `1.1`, `1.4`, `1.5`, `1.6`
- **Scope & Files:**
  - `sandbox/commands/host_stack.py:1084`, `sandbox/hosting/server_cli_dispatch.py:336`, `sandbox/commands/hosting.py:9647`, `sandbox/commands/instances_cmd.py`.
  - Ensure `sb host stack list --remote <R> [--name <slug>] [--query <text>] --json` executes as a **bounded, source-independent owner read** from any working directory — never requiring cwd `sandbox.hosting.yml` and never triggering git source staging on joined remotes.
  - Enrich every returned stack and legacy host target entry (preserving all existing JSON keys, `unknown`, and truncation indicators) with:
    - `urls` (app, admin, hub, mailpit, tailnet)
    - `panel_url` (exact Sandbox web panel URL for that stack/target)
    - `lifetime` / `expires_at`
    - `compose_project`
    - `commands`: exact copy-pasteable argv arrays/strings for `delete_cmd`, `login_cmd`, `exec_cmd`, and `logs_cmd`.
  - Fix `sb host status --remote <R> --all` (`hosting.py:9647`): instead of failing with `missing sandbox.hosting.yml`, either route to the same source-independent remote summary or emit a clear structured pointer to `sb host stack list --remote <R>`.
  - Add `--dry-run` preview support to `sb instance delete` (matching `host destroy`'s safe preview behavior) so every teardown verb supports dry-run -> `--confirm` without adding a risky batch `sb rm` verb.
  - Document top-level JSON schemas in `--help` for `remote list`, `host stack list`, `instance list`, and `workspace list`.
- **Invariants:** Never read/expose secrets; preserve exact existing JSON fields for backwards compatibility; preserve `unknown` / partial truncation flags; keep `instance delete` incarnation/ownership checks intact.
- **Acceptance:**
  - From `/tmp` (no `sandbox.hosting.yml`, no git repo), `sb host stack list --remote <R> --name <slug> --json` succeeds in 1 call and includes `panel_url` + `delete_cmd`.
  - `sb instance delete <name> --dry-run --json` performs zero mutations and previews exact artifacts.

### Task 1.4 — Acceptance-First, Bounded Wait & Resumable `sb job-wait` (Nested-Job Aware)
- **Boundary:** Client-only · **Depends on:** `0.4` · **Parallel with:** `1.1`, `1.3`, `1.5`, `1.6`
- **Scope & Files:**
  - `sandbox/commands/jobs_runtime.py:580-602`, `sandbox/commands/host_stack.py:369,949-960,1537`, `sandbox/commands/hosting.py:3461-3502`, `sandbox/application/job_service.py:722-745`, `sandbox/cli.py` / `sandbox/registry.py`.
  - **Acceptance-first contract (all async submissions):**
    - Generate/bind a known `request_id` before transport so even a killed command has a deterministic lookup key.
    - Keep detached submission as default.
    - When `--wait` is passed on `job-start`, `host stack up`, `host stack down`, `host apply`, or `deploy`:
      - Require/default a **bounded observation budget** (`--wait-timeout SECONDS`, e.g. default `20`s when `--wait` is set, caller-configurable up to e.g. `480`s to stay below 10-min agent Bash caps).
      - Flush the accepted `job_id` + `request_id` immediately on stderr (human mode) while keeping `--json` strictly a **single valid JSON document** on stdout.
      - Retry transient SSH/read blips inside the budget.
      - Distinguish 3 non-terminal / ambiguous outcomes cleanly:
        1. `status: "pending"` (accepted, still running when `--wait-timeout` expires — exit with dedicated non-zero/pending status + exact `resume_cmd: "sb job-wait <job_id> --remote <R>"`).
        2. `status: "observation_unavailable"` (accepted receipt proven, subsequent status read failed — safe to run `resume_cmd`, NEVER replay submission).
        3. `status: "acceptance_unknown"` (admission itself unproven — lookup by `request_id` before any idempotent replay).
  - **Single resumable observer (`sb job-wait <job_id|request_id> --remote <R> [--max-seconds N] [--json]`):**
    - Uses the owner's bounded read projection (so read-only observation does not mutate leases/workspaces).
    - Automatically traverses the retained `child_jobs` relation from outer `server-cli` parent -> nested `host apply` child, validating expected child `request_id`, target, and source lineage (**never** scraping child IDs from stdout text).
    - Returns one structured summary: `{ok, status, job_id, request_id, child_job_id, child_status, phase, urls, panel_url, login_cmd, tail_output, error_code, next_step, resume_cmd}`.
- **Invariants (Sol Critical Check):**
  - Acceptance, completion, and delivery remain distinct facts. Parent job succeeding after submitting child establishes acceptance only — never report `ok: true` until the validated child reaches terminal `succeeded` + delivery evidence agrees.
  - Keep `tests/test_architecture_boundaries.py` updated cleanly if `job-wait` is added via `CommandSpec` (or add `--wait` / `--follow-children` to `job-status` to avoid adding a 98th top-level command — decide cleanly during implementation; `sb job-status <id> --wait --max-seconds N --follow-children` avoids adding another command name!).
- **Acceptance:**
  - Unit/integration tests cover: (a) lost acknowledgement -> lookup by `request_id`, (b) `--wait-timeout` expiry -> `pending` + `resume_cmd`, (c) parent succeeded + child failed -> `ok: false` with child error, (d) wrong/stale child lineage rejected, (e) transient read blip retried without losing receipt.
  - Healthy long apply takes **1 submission + 1 observation** after completion, zero blind replays.

### Task 1.5 — Eliminate Raw Python Tracebacks, `.cli-venv` Race & `job-cancel` Error Wrapping
- **Boundary:** Client-only · **Depends on:** `0.4` · **Parallel with:** `1.1`, `1.3`, `1.4`, `1.6`
- **Scope & Files:**
  - **Non-git `--project-dir`** (`sandbox/transports/remote_jobs.py:726-760`, `sandbox/core/_remote.py:638,2342-2354`): catch `RuntimeError` from `current_branch` / git check before upload and return structured `source_not_git_checkout` naming the exact supplied `--project-dir` (never an unrelated ancestor like `/Users/alim`) with a 1-line fix (`git init` or pass a git checkout).
  - **SSH / home-resolution timeouts** (`sandbox/core/_remote.py:1545-1592`, `sandbox/commands/jobs_runtime.py`): catch `RemoteHomeResolutionTimeout` and `subprocess.TimeoutExpired` across `job-start`, `job-status`, `job-output` and emit structured retryable JSON (`remote_home_resolution_timeout` / `remote_ssh_timeout`) with zero Python traceback. Keep `_HOME_CACHE` invocation-scoped (do not persist across invocations without registration-generation invalidation).
  - **`.cli-venv` concurrent bootstrap race** (`sandbox/core/_config.py:64-135`): wrap `bootstrap_cli_dependencies()`, `_create_cli_venv()`, `_ensure_cli_requirements()`, and stamp publication under an exclusive `fcntl.flock` lockfile + atomic staging directory (`os.replace`) so concurrent first `sb` calls wait cleanly instead of failing with `EEXIST` or `shutil.rmtree` under foot.
  - **`job-cancel` terminal code propagation** (`sandbox/commands/jobs_runtime.py:864`, `sandbox/transports/remote_jobs.py`): reproduce & fix remote typed-code propagation so cancelling an already-finished remote job returns `already_terminal` (non-transport outcome), never `remote_job_transport_error` + "No remote job receipt".
- **Acceptance:**
  - `sb job-start --remote <R> --project-dir /tmp/non-git --json -- true` exits non-zero with valid JSON containing `"code": "source_not_git_checkout"` and `/tmp/non-git` (never `/Users/...` or `Traceback`).
  - Parallel 4-process cold `.cli-venv` bootstrap test succeeds 4/4 with zero `EEXIST` errors.
  - `job-cancel` on a terminal remote job returns `already_terminal`, not transport failure.

### Task 1.6 — Fix Misleading Remedies, Auto-Update Noise & CLI Paper Cuts
- **Boundary:** Client-only · **Depends on:** `0.4` · **Parallel with:** `1.1`, `1.3`, `1.4`, `1.5`
- **Scope & Files:**
  - **Fix blind `remote up` remedy** (`sandbox/commands/hosting.py:9762-9764`): replace hardcoded `"update the remote with: ./sb remote up"` with `sandbox/remote_runtime/refusal.py:remedies_for` so agents are never told to overwrite a shared server's code line when a matching local controller exists.
  - **Auto-update noise & visibility** (`sandbox/controller_update/engine.py:236,372-376`, `sandbox/controller_update/hook.py:112`): demote/suppress `sb: controller not updated: remote ... is not on origin/main` stderr noise when the remote is already protocol-compatible; surface any controller update/skip notice cleanly inside `--json` metadata instead of corrupting stderr/stdout parsing.
  - **Dirty working tree + `--source-commit`** (`sandbox/commands/jobs_runtime.py`, `sandbox/transports/remote_jobs.py`): when `--source-commit <sha>` is explicitly passed on a dirty working tree, either archive/stage that exact commit cleanly or fail fast with a clear `dirty_tree_conflicts_with_source_commit` error — never silently upload dirty files while ignoring `--source-commit`.
  - **`secrets run` duplicate flags** (`sandbox/commands/secrets.py:122`): reject repeated single-value `--key`/`--destination` flags with a clear hint pointing to repeatable `--secret KEY=DEST`, instead of silently binding only the last pair.
  - **`remote ssh` command length error** (`sandbox/commands/remote.py:303`): include the exact 4,096-character limit and observed byte/char length in the refusal message.
  - **Plan/apply read-only parity & display label** (`sandbox/commands/host_stack.py:860`, `sandbox/hosting/server_cli_here.py:243`): run shared read-only preflight checks (including `wildcard_name_ineligible` and dotted-dir/slug rules) during `--plan` as well as under apply authority; carry a validated display label via the existing `--here` mechanism (never trusting spoofable `git user.name` as ownership/reaper authority).
- **Acceptance:** Focused unit test for each of the 6 paper cuts passes via `run_test_process`.

---

## 5. Phase 2 — Server Diagnostics, Redaction, Contention & `748285b72` Hardening (Server Tolerant · M)

*All Phase 2 changes keep existing wire `code` values stable (adding only backwards-compatible `reason` fields) so old controllers work without a `CONTROL_PROTOCOL_SPOKEN` bump. Deployed via `sb remote service migrate` on `xspeed-dev`.*

### Task 2.1 — Harden Merged B-Tree Job-Registry Evidence Reader (`748285b72`)
- **Boundary:** Server-side · **Depends on:** none (already merged on `HEAD`) · **Parallel with:** `2.2`, `2.3`, `2.4`
- **Scope & Files:** `sandbox/jobs/_trace_snapshot.py`, `sandbox/commands/hosting.py:9765`, `tests/test_job_trace_snapshot.py`, `tests/test_delivery_admission.py`.
- **Concrete Fixes (from independent review of `748285b72`):**
  1. Replace single raw `os.pread(descriptors[''], len(data), ...)` at `_trace_snapshot.py:322` with looped `_read(...)` so partial POSIX reads on 64 KiB pages or EINTR cannot falsely reject valid admissions; re-verify base `header` bytes `0..99` (`L311`) when page 1 came from WAL.
  2. Tighten B-tree bounds/cycle checks:
     - Require `cell + 4 <= pages.usable` for interior nodes (`L360,447,466,491`) so corrupt cells near the end of usable space never read reserved bytes or `<4` bytes silently.
     - Add a `seen_overflow` cycle-detection set in `_payload()` (`L379-384`) and assert `_require(following == 0)` after the loop completes.
     - Move `_require(offset + width <= len(payload))` before `int.from_bytes` / `.decode('utf-8')` in `_record()` (`L400-418`).
  3. Add unit tests covering: short/chunked `pread` verification, overflow-page cycles, corrupt interior cell offset, and `hosting.py:9765-9768` CLI output for `recovery_job_evidence_unavailable`.
  4. Surface live registry DB + WAL byte sizes in `sb remote service diagnostics --json` so a stalled WAL checkpoint approaching the 256 MiB `WAL_BYTES` cap is visible before it blocks admission.
- **Acceptance:** Full `tests/test_job_trace_snapshot.py`, `tests/test_delivery_admission.py`, and `tests/test_delivery*.py` pass.

### Task 2.2 — Bounded `reason` Sub-Field on Closed Server Target-Selection & Exec Contracts
- **Boundary:** Server-tolerant + Client hint rendering · **Depends on:** none · **Parallel with:** `2.1`, `2.3`, `2.4`
- **Scope & Files:** `sandbox/hosting/server_target_selection.py:32-33,195-334`, `sandbox/application/server_cli_exec.py:38-45,210`, `sandbox/hosting/server_cli_exec_client.py:73-109`.
- **Concrete Fixes:**
  - Keep the outer `code` (`host_server_target_evidence_unavailable` / `server_cli_exec_target_unavailable`) **100% stable** so un-updated controllers continue handling it cleanly.
  - Add a bounded `reason` enum field across the 25 bare `_refuse()` sites in `_read_exec_snapshot()`: e.g. `compose_file_drift` (with a safe project-relative locator like `deploy/sandbox/compose.yml`, never absolute host paths or file contents), `lifetime_record_missing`, `summary_missing`, `recovery_repo_unreadable`, `container_label_mismatch`, `store_truncated`.
  - Update `server_cli_exec_client.py` to render targeted, accurate remediation hints based on `reason` (e.g. for `compose_file_drift`, name the modified relative file instead of telling the agent "no lifetime record; run stack up").
- **Invariants:** Never echo remote host paths, env values, or compose file contents; old controllers ignoring `reason` still work identically.
- **Acceptance:** Unit tests verify every `reason` class renders a distinct hint and passes cleanly through `server_cli_exec.py` + pinned old-client parser test.

### Task 2.3 — Safe Redaction Hints & `[REDACTION_FAILED]` Boundary Flush
- **Boundary:** Server + Client (`services/redaction.py`) · **Depends on:** none · **Parallel with:** `2.1`, `2.2`, `2.4`
- **Scope & Files:** `sandbox/services/redaction.py:211-228,295-360`, `sandbox/transports/remote_jobs.py:766`, `sandbox/application/server_cli.py:302`.
- **Concrete Fixes:**
  - **Keep `argv_contains_credentials` strictly fail-closed** (never weaken credential regexes on persisted argv). Return only the matched *rule class* (`assignment`, `bearer`, `url_userinfo`, `private_key`, etc. — never the triggering value) plus the exact safe alternative (pass via stdin, project-relative file, or `sb secrets run`).
  - **Fix `[REDACTION_FAILED]` on long non-secret Vitest/JSON lines** (`StreamingRedactor.max_pending_bytes = 65_536`): flush safely at whitespace and bounded-lookback length boundaries for non-matching prefixes instead of discarding entire 64 KiB+ test-summary lines, while keeping `[REDACTION_FAILED]` intact as a security signal for genuine unredactable states (`server_config/policy.py:109`, `instances_cmd.py:319-394`).
- **Acceptance:**
  - Synthetic tests prove credentials split across arbitrary chunk boundaries (including 65,536-byte edges) are still 100% redacted.
  - Long 120 KiB Vitest/JSON output without secrets passes through intact with zero `[REDACTION_FAILED]`.
  - `tests/test_redaction_parity.py` passes.

### Task 2.4 — Split `workspace_materialization_busy` & Fix `push_commits` Ref-Lock Races
- **Boundary:** Server + Client · **Depends on:** none · **Parallel with:** `2.1`, `2.2`, `2.3`
- **Scope & Files:** `sandbox/workspaces/checkout.py:452-530`, `sandbox/application/workspace_service.py:794-815,2219`, `sandbox/transports/remote_jobs.py:410`, `sandbox/core/_remote.py:2406-2494`.
- **Concrete Fixes:**
  - Split `workspace_materialization_busy` by finite cause (`checkout_guard_held`, `active_job_owns_workspace`, `materialization_lock_held`, `restore_publication_race`) and include the verified holder `operation_id` / `job_id` whenever present.
  - Surface it as its own structured `workspace_busy` error (not disguised under generic `remote_job_transport_error`), and allow bounded pre-acceptance waiting (`--lock-wait`) **only** when the owner proves a transient pre-acceptance lock conflict.
  - In `push_commits()` (`_remote.py:2406-2494`): reuse the existing immutable SHA-ref (`refs/heads/sandbox-source-<sha>`) where branch semantics permit so parallel submissions of the same commit don't collide on `refs/heads/master`, and add bounded backoff retry specifically on Git `cannot lock ref` / `reference already exists` (handling multi-controller contention).
- **Acceptance:**
  - Parallel 3-way `job-start` test submitting the same commit to 3 distinct workspaces succeeds 3/3 with zero `cannot lock ref` failures.
  - Busy-workspace refusal test verifies exact cause + holder ID + non-transport error code.

### Protocol 28 Rollout Notes
- **Task 2.2:** the server-side `reason` classes and the client hint rendering ship at protocol 28, but the `reason` key is not serialized on the wire yet. Wire serialization ships in a dedicated protocol 29 release with its own `CONTROL_PROTOCOL_SPOKEN` bump and shape-manifest update.
- **Task 2.4:** `busy_cause` and `holder_job_id` are additive, optional keys inside the busy refusal's `detail`. Protocol 28 accepts them: an older controller's allowlist drops them and still sees the unchanged `workspace_materialization_busy` code. Registering them in the protocol shape manifest is tracked for protocol 29.
- Neither item changes a payload shape that `tests/test_remote_runtime_protocol_shapes.py` records, so `CONTROL_PROTOCOL_SPOKEN` stays at 28.

---

## 6. Phase 3 — Eliminate Apply/Teardown Global `state.lock` Stalls (Server Migrate · L)

*Requires `docs/decisions/0001-hosting-state-lock-reservation.md` + independent review before merge.*

### Task 3.1 — Decision Record 0001 & Finish Spec 060 Per-Target State Isolation
- **Boundary:** Server-side · **Depends on:** `0.1`, Phase 2
- **Scope & Files:**
  - Author `docs/decisions/0001-hosting-state-lock-reservation.md` (`paths: [sandbox/hosting/recovery/**, sandbox/hosting/state_partition/**, sandbox/commands/hosting.py, sandbox/hosting/destroy.py]`) documenting what MUST stay globally serialized (loopback port allocation, cross-project hostname ownership, coverage-owner conflicts, top-level metadata) vs what is per-target.
  - Audit and finish converting remaining unconverted remotes to spec 060 per-target state files (`sandbox/hosting/state_partition/layout.py:279-302`).
  - Update `persist()` so it does **not** unconditionally call `write_legacy(legacy)` when top-level legacy keys (`coverage_release_pending`, `version`) did not change — preventing lost updates when global lock scope is shortened.
- **Acceptance:** Unit tests verify per-target writes do not clobber sibling targets or rewrite unchanged legacy `hosts.json`.

### Task 3.2 — Reserve-Then-Release Pattern in `host apply`
- **Boundary:** Server-side (`migrate` on `xspeed-dev`) · **Depends on:** `3.1`
- **Scope & Files:** `sandbox/commands/hosting.py:9955-10096`, `sandbox/hosting/recovery/repository.py:348-397`, `sandbox/hosting/destroy.py:705-784`.
- **Concrete Design:**
  1. Acquire per-target lock (`target_mutation_port("apply")`).
  2. **Brief global `state_lock` (Phase A — Reserve):** check `hostname_ownership.assert_available` (`L9977`), coverage-owner conflicts (`L9971`), and loopback port allocation (`L9993-9999`); persist a durable `pending` reservation record; release `state_lock`.
  3. **Per-target only (Phase B — Effects):** run compose, healthchecks, edge route, and DNS under the per-target lock only; every mid-apply state checkpoint (`L10024,10081,10093`) performs a fresh per-target read-and-patch / generation-checked commit (never writing back a stale whole-`state` dict).
  4. **Brief global `state_lock` (Phase C — Commit/Drop):** finalize or drop the reservation atomically.
- **Invariants:** Two concurrent applies on different targets can never allocate the same loopback port or claim the same hostname; crashed mid-apply leaves reservation visible for Spec 054 recovery; `host destroy` on stack A completes immediately without waiting behind stack B's 10-minute apply.
- **Acceptance:**
  - Concurrency test proves: (a) two simultaneous applies never collide on port or hostname, (b) `host destroy` on stack A completes in `<5s` while stack B's apply is mid-flight, (c) simulated crash mid-Phase-B preserves recoverable fenced state.

---

## 7. Phase 4 — Fast-Lane Exec, Tolerant WP Reader & Pre-Effect Claim Release (Server First -> Client · M)

*Gated on Task `0.3` telemetry confirming real queue starvation / skew frequency. Requires `docs/decisions/0002-fast-lane-exec-and-tolerant-wp.md` + independent review.*

### Task 4.1 — Reserved `server-exec` Fast-Lane Slots & `sb wp --remote --stack`
- **Boundary:** Server migrate first, then Client · **Depends on:** `0.3` telemetry, `2.2`
- **Scope & Files:**
  - Author `docs/decisions/0002-fast-lane-exec-and-tolerant-wp.md` (`paths: [sandbox/jobs/scheduler.py, sandbox/application/server_cli_exec.py, sandbox/commands/wp.py]`).
  - `sandbox/jobs/scheduler.py:180,272-318` & `sandbox/application/server_cli_exec.py:236-275`:
    - Reserve **1–2 dedicated slots** beyond `max_parallel` exclusively for `server-exec` jobs whose admission-enforced deadline is `<= 120s` (clamped/verified at admission, never trusted from caller).
    - Reserved slots skip `older_candidate` FIFO wait **only**; they MUST still enforce `min_free_memory_mb` / `min_free_disk_mb` floors and `exec_reaper.claim_instance`, and MUST NOT be borrowable by nested jobs (`borrows_parent_slot`).
  - `sandbox/commands/wp.py`: add `--stack <slug>` support on `sb wp --remote <R> --stack <slug> -- <wp args>` routing through fast-lane `host exec` against the stack's WordPress service, eliminating `sb remote ssh ... docker exec ... wp` fallbacks.
- **Acceptance:**
  - Scheduler test proves a 10s `server-exec` runs immediately while `max_parallel` is saturated by batch test jobs, refuses reserved-lane admission if deadline `> 120s`, and still pauses when memory/disk floor is breached.
  - `sb wp --remote <R> --stack <slug> -- core version` works in 1 call.

### Task 4.2 — Tolerant Remote-WP Revision Reader (No Protocol Bump)
- **Boundary:** Server migrate first, Client switch second · **Depends on:** `0.3` telemetry
- **Scope & Files:** `sandbox/core/_remote.py:3501-3527`, remote WP handler.
- **Concrete Design:**
  - **Leave exact-revision checks untouched** in `sandbox/resources/host_memory/remote.py:55,89,116` and `sandbox/resources/cleanup_routine/host.py:46` (those bind plan-to-apply revision identity).
  - Step 1 (Server): update remote-WP control handler to accept **either** matching `expected_runtime_revision` **or** a compatible `CONTROL_PROTOCOL_SPOKEN` verdict (`verdict.py:52-83`), keeping strict equality when `--strict-runtime` is set. Migrate `xspeed-dev`.
  - Step 2 (Client, after migrate): send protocol compatibility when not `--strict-runtime`, eliminating skew refusals without bumping `CONTROL_PROTOCOL_SPOKEN`.
- **Acceptance:** Cross-version test proves an older pinned controller AND a newer controller both succeed against the migrated server.

### Task 4.3 — Strict Pre-Effect Port/Claim Release (Spec 054 Compliant)
- **Boundary:** Server-side · **Depends on:** `3.2`
- **Scope & Files:** `sandbox/commands/host_stack.py:938-947`, `sandbox/commands/hosting.py:6544,10099`.
- **Concrete Design:**
  - Release an exact fresh port/reservation claim **only** when there is authoritative proof of pre-effect refusal:
    1. Admission returned `refused` before acceptance, **OR**
    2. The delivery record explicitly proves `effects_started: False` AND ownership/generation is unchanged.
  - **Never** release on `acceptance_unknown`, missing containers, lost replies, or fenced targets (Spec 054 invariant: unknown outcomes stay fenced until resolved).
- **Acceptance:** Tests verify (a) pre-effect admission refusal frees the fresh port for immediate retry, (b) `acceptance_unknown` or `effects_started: True` keeps the port and fence locked.

---

## 8. Rollout & Verification Checklist (Per Phase)

| Gate | Phase 0 | Phase 1 | Phase 2 | Phase 3 | Phase 4 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Targeted unit + regression tests (`run_test_process`) | Required | Required | Required | Required | Required |
| Full `tests/test_architecture_boundaries.py` & `test_skill_mirrors.py` | Required | Required | Required | Required | Required |
| Real CLI exercise (`./sb` against local/staging) before regressions | Required | Required | Required | Required | Required |
| 1-file `docs/decisions/NNNN-*.md` committed | Template | — | — | `0001` | `0002` |
| Independent read-only review (Opus / Sol) before merge to `latest` | Optional | Recommended | Required | Required | Required |
| Pinned old-controller compatibility test | — | — | Required | Required | Required |
| Owner-approved `sb remote service migrate` on `xspeed-dev` + rollback command | — | — | Required | Required | Required |

---

## 9. Explicitly Cut / Deferred (With Revisit Triggers)

| Item | Decision | Why Cut / Revisit Trigger |
| :--- | :--- | :--- |
| `sb rm` (unified batch delete across stacks/instances/workspaces) | **Cut** | Highest blast-radius risk against spec 090 keep-set & shared image custody (`e8f710182`). Emitting exact `delete_cmd` in inventory + `--dry-run` on existing verbs delivers ~90% of the benefit safely. |
| New `sb ls`, `sb find`, `sb host stack info` top-level/new verbs | **Cut** | Adds 3 more command names on top of 97. Enrich `sb host stack list --remote <R> [--name <slug>] --json` instead. Revisit only if post-Phase-1 traces show agents regularly querying >= 3 resource families in one turn. |
| Flat -> nested `argparse` grammar rewrite | **Cut** | Breaks `command_selection.py` security deny-lists (`secrets reveal/run`, `host exec`), breaks legacy flag ordering (`host --remote R stack down`), and risks cross-revision server parsing. Revisit only if leaf `--help` filter (`1.1`) fails to hold help-lookup turns to 1. |
| `--re-lay` single-service env update & template readiness hooks | **Deferred** | High complexity; revisit after Phase 1+2 if `xspeed-dev-setup/stacks/full-stack.sh` still accounts for >20% of multi-turn deploy failures in `sb feedback digest`. |
| Docker dev address-pool reroute (`spec 063`) | **Deferred** | Dev-only ranges are inert without `state.json`; revisit only if `docker_network_capacity_unavailable` reappears after `xspeed-dev` daemon pool expansion. |
| Local `cli-metrics.jsonl` telemetry & 97-command `--help` regrouping | **Deferred** | Revisit after Phase 1 (`sb feedback digest` + leaf `--help` filter + `sb guide --search`) if discovery friction remains measurable. |
