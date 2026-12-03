# Implementation Plan: Keep-set-first host cleanup routine

**Branch**: `feat/keep-set-cleanup` (stacked on `fix/remote-probe-progress` 047cd1e3) | **Date**: 2026-12-03 | **Spec**: [spec.md](spec.md)

## Summary

The daily routine (`sb resources routine --routine-run`, host-local under systemd)
gains a keep-set pass. Evidence the probe already gathers (deploy-src entries with
registry, job, hosted and container bindings; volumes; leases; hosted sites) is
combined with new host-local evidence (git state, open files and process cwds,
pins, host cleanup policy, Docker images, all volumes, build cache, `/tmp`,
privileged attribution). One pure policy module decides keep reasons, ownership
and candidates. Removal of checkouts and workspace volumes stays on the existing
probe executor (plan-bound, revalidated, manifest). New kinds (anonymous volume,
image tag, build-cache trim, tmp item) are removed by a host-local executor that
revalidates each item and appends to the same run manifest. No remote protocol,
job service or generator change.

## Technical Context

**Language/Version**: Python 3.11+ stdlib plus existing Sandbox modules
**Primary Dependencies**: `sandbox.resources.reclaim` (tier policy),
`sandbox.resources.reclaim_service` (plan/cleanup), `sandbox.resources.cleanup_routine`
(run, store, contract), `sandbox.core._docker.local_runtime_remote_only` (engine choke
point), `sandbox.core._config.load_config` (host config)
**Storage**: host config `resources.cleanup_policy` (sandbox.local.yml on the host);
pins `$SANDBOX_HOME/runtime/resources/cleanup-routine/pins.json` (0600); previews
`.../cleanup-routine/previews/<plan_id>.json`; run records and manifests unchanged paths
**Testing**: unittest with synthetic subprocess environments (`tests.subprocess_support`);
fake docker/git/proc evidence injected through function parameters
**Target Platform**: Linux host running the routine as the Sandbox user
**Constraints**: bounded subprocess timeouts; privileged reads only via `sudo -n`
read-only commands; no parent env passthrough in tests; existing JSON contracts additive only

## Design

### Host cleanup policy (`resources.cleanup_policy`)

```yaml
resources:
  cleanup_policy:
    mode: keep_set            # absent/legacy = today's behavior
    idle_window: 24h
    build_cache_cap: 10GB
    dedicated: true
    cotenants:                # required for dedicated-host ownership
      - name: miu
        tmp_globs: ["miu-*"]
        docker_labels: ["miu.ci-net=1"]
        image_repos: ["catthehacker/ubuntu"]
        container_globs: ["act-*"]
        network_names: ["miu-ci"]
      - name: infisical
        compose_projects: ["sandbox-infisical-office"]
```

A malformed or missing `cotenants` list with `dedicated: true` sets
`declarations_available = false` (FR-004).

### Modules

- `sandbox/resources/keepset/policy.py` (pure): `HostCleanupPolicy` parse/validate;
  `ownership(item, policy)`; `keep_reasons(...)`; `select(evidence, policy, now)` returning
  `KeepSetPlan(candidates, kept, unknown, cache, attribution, legacy_globs)`;
  `reconcile_attribution(...)`.
- `sandbox/resources/keepset/evidence.py`: host-local collectors, each returning
  `(data, complete: bool, reason)`: `docker_objects()` (containers incl. stopped with
  mounts, labels, image IDs; volumes with labels/created; images with tags/created/labels;
  build cache records with last-used/size/in-use/shared; via `docker` with timeouts and the
  remote-only choke point); `git_state(path)`; `process_paths()` (own-uid `/proc/*/cwd`
  and `/proc/*/fd`); `tmp_items(uid)`; `privileged_attribution()` (`sudo -n` du of the
  Docker root, container log sizes, deleted-open files; optional); `pins()`.
- `sandbox/resources/keepset/apply.py`: per-kind revalidate + remove + manifest append:
  anonymous volume (`docker volume rm`, engine refuses in-use), image tag (`docker image rm
  <repo:tag>` without force), build cache (`docker builder prune -f` with
  `--max-used-space` falling back to `--keep-storage`, capped at policy), tmp item
  (direct child of `/tmp`, owned by uid, not symlink, not co-tenant, not open, still idle).
- `sandbox/resources/reclaim.py`: `tier_candidates(..., keep_set=None)` where
  `keep_set = KeepSetContext(window_seconds, kept_names: Mapping[name, reason],
  allow_unmeasured: bool, keep_container_bound: bool)`. With it: default window from
  context; entries named in `kept_names` are skipped with that reason; container-bound
  STOPPED/LIVE entries are skipped unless `finished_job_idle` (FR-012); BASE/ORPHAN/
  REGONLY expired allowed; unmeasured allowed with `bytes=0` and `size_state` reported.
  Without `keep_set`, behavior is byte-for-byte unchanged.
- `sandbox/resources/reclaim_service.py`: `plan(..., keep_set=None, only_locators=None)`
  passes through; `only_locators` narrows candidates (subset selector).
- `sandbox/resources/cleanup_routine/run.py`: when `mode == keep_set`: collect evidence;
  if any safety evidence incomplete -> refuse general passes (record reasons); compute
  host-local kept names (pins, git dirty/unpushed/unverifiable, open/cwd); run safe pass
  and keep-set pass with `keep_set` context and no globs; run host-local executor for new
  kinds; write attribution, kept-by-reason, unknown, legacy-glob report (runs 1-7) into the
  run record (`keep_set` key, additive). Legacy mode unchanged.
- `sandbox/commands/resources.py`: host-only `--routine-preview` (plan + attribution, writes
  preview file, removes nothing) and `--routine-apply-preview <plan_id> --select-file <path>`
  (one-time: only approved identities, no reaper, rules re-applied, workspace needs all its
  containers approved); `resources pin|unpin|pins <name> --local`.

### Identity

`kind + ":" + locator` plus an evidence digest (mtime, size state, labels, created time,
image ID). A preview item whose digest differs at apply is skipped as `changed`.

## Constitution Check

- II Registry: hosted sites and workspace ownership come from the probe's registry
  projection; no new direct registry JSON reads.
- IV Live verification: preview on xspeed-dev through supported commands before enabling.
- V Docs with code: `docs/resource-monitoring.md`, `AGENTS.md` gotcha note, skill text.
- VI Parity: legacy mode retained; keep_set opt-in per host.

## Project Structure

```text
specs/090-keep-set-cleanup/{prd,spec,plan,tasks}.md
sandbox/resources/keepset/{__init__,policy,evidence,apply}.py
sandbox/resources/reclaim.py, reclaim_service.py
sandbox/resources/cleanup_routine/run.py
sandbox/commands/resources.py
tests/test_keepset_policy.py, tests/test_keepset_apply.py, tests/test_cleanup_routine_keepset.py
docs/resource-monitoring.md
```

## Complexity Tracking

| Choice | Why | Simpler alternative rejected |
|---|---|---|
| Host-local executor for new kinds | Avoids probe/protocol change | Extending the remote probe program changes the wire and the generator |
| Reuse probe executor for checkouts | Keeps stack teardown, stray rules and manifests | Reimplementing teardown risks data loss |
