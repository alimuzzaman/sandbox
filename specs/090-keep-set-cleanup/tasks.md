# Tasks: Keep-set-first host cleanup routine

Order follows AGENTS.md: implementation first, then real CLI runs, then regression tests.

## Phase 1: Policy core (US1, US2, US3)

- [x] T001 Create `sandbox/resources/keepset/__init__.py` and `policy.py`: `HostCleanupPolicy` parse/validate (`mode`, `idle_window`, `build_cache_cap`, `dedicated`, `cotenants`), declarations_available flag
- [x] T002 `policy.py`: ownership verdicts (sandbox root, sandbox label, dedicated-host rule gated by declarations, co-tenant, unknown)
- [x] T003 `policy.py`: keep reasons per item and candidate selection for volumes, image tags, build cache (cap, LRU, protected-by-reason, excess), tmp items
- [x] T004 `policy.py`: attribution reconciliation (attributed + unknown + unexplained, shared layers once, net vs removal-attributed) and legacy-glob "would have kept" report

## Phase 2: Evidence and executor

- [x] T005 `evidence.py`: docker objects (containers incl. stopped, volumes, images, build cache) behind `local_runtime_remote_only`, bounded timeouts, completeness flags
- [x] T006 `evidence.py`: git state, own-uid process cwd/open files, `/tmp` items, pins store, optional `sudo -n` attribution
- [x] T007 `apply.py`: per-kind revalidate + remove + manifest append; stop on lost evidence; digest-based `changed` skip

## Phase 3: Integration

- [x] T008 `reclaim.py`: `KeepSetContext` in `tier_candidates` (window, kept names, unmeasured allowed, container-bound rule with FR-012); legacy path unchanged
- [x] T009 `reclaim_service.py`: `plan(keep_set=, only_locators=)`
- [x] T010 `cleanup_routine/run.py`: keep_set mode orchestration, refusal on missing safety evidence, no globs, run-record `keep_set` block, legacy-glob counter (7 runs)
- [x] T011 `commands/resources.py`: `--routine-preview`, `--routine-apply-preview --select-file`, `pin|unpin|pins`

## Phase 4: Docs

- [x] T012 `docs/resource-monitoring.md` keep-set section; AGENTS.md gotcha; skill text where cleanup routine is described

## Phase 5: Verify

- [ ] T013 Run real CLI locally against fixtures (`--routine-preview` with fake evidence dirs) and on xspeed-dev only after authorization (local part done 2026-12-03 against temporary SANDBOX_HOMEs; xspeed-dev run awaits authorization)
- [x] T014 Regression tests: policy (ownership, keep reasons, cache, declarations off, FR-012), apply (revalidation, changed, lost evidence), routine (refusal, legacy unchanged, records), CLI (preview, select-file subset, workspace incomplete approval)
- [x] T015 Full resource test suite and protocol-shape test; compare failures to origin/latest baseline
