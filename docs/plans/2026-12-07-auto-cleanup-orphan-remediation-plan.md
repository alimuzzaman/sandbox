# Auto-Cleanup Orphan Remediation & `xspeed-dev` Storage Hygiene Plan

**Date:** 2026-12-07
**Baseline commit:** `28386153e` (`origin/latest`, Control Protocol 30)
**Target host audited:** `xspeed-dev` (`207 GB / 296 GB` used, `74%`, `77 GB` free)

---

## 1. Evidence Summary (Manual Full Inventory of `xspeed-dev`)

| Storage Bucket | Measured Size | Orphaned / Reclaimable | Root Cause |
|---|---|---|---|
| Docker Local Volumes | `31.37 GB` (`249`) | `21.40 GB` (`180` dangling: `171` anonymous 64-hex, `5` `act-CI-*`, `4` `xs-rexenv-*`) | Spec 057 skips all unlabelled volumes (`volume_not_workspace_scoped`: grew `15 -> 204` since Nov 11); container teardowns without `-v` leak `redis`/`postgres`/`nginx` `VOLUME` dirs. |
| Docker Images | `39.14 GB` (`110`) | `18.15 GB` (`44` unused) | Host is on spec 057 (no `resources.cleanup_policy.mode: keep_set`). |
| Docker Build Cache | `23.92 GB` (`583`) | `13.32 GB` | Same — spec 057 never trims build cache. |
| `~/sandbox/deploy-src/` | `45 GB` (`38.63 GiB`) | `~26+ GiB` stale + `2,071` hidden locks | `18` legacy `--exclude` globs (`check*-source*` alone holds `15.61 GiB` of 15–17d checkouts); `2,067` `.sandbox-admission-*.lock` files never cleaned; `266` base checkouts (`10.72 GiB`) require `keep_set`/tier-all. |
| `~/sandbox/runtime/wp-*` | `1.36 GiB` (`14` dirs) | `1.36 GiB` (`14/14` unregistered) | Neither spec 057 nor spec 090 sweeps unregistered `runtime/wp-*` directories. |
| `~/sandbox/runtime/jobs/` | `1.3 GB` | `~1.0 GB` (`38,040` job dirs back to Nov 17 + `2,766` legacy `workspaces/` dirs) | Scheduled cleanup routine never invokes bounded `job-retention` or legacy `runtime/jobs/workspaces/` pruning. |
| `~/sandbox/runtime/hosting/follow/work/` | `3.2 GB` (`9` dirs) | `237 MB` (`work/xsn`) | Removing a follow deletes `follows/<name>.json` but leaves `follow/work/<name>` behind; neither follow teardown nor `keep_set` sweeps orphans. |
| `~/sandbox/runtime/resource-plans/` | `23 MB` (`70` files) | Expired plan JSON files | Never pruned by the routine. |
| Expired hosted stack `gs` | Expired `2026-11-25` | 1 stuck Caddy stack | Spec 057 skips Caddy stacks (`front_door_capability_unavailable`); spec 090 `keep_set` reaps expired Caddy stacks automatically. |

### Verified Co-Tenants on `xspeed-dev` (Must Be Protected)
- **`miu`**: `tmp_globs` (`miu-*`), `docker_labels` (`miu.ci-net=1`), `image_repos` (`catthehacker/ubuntu`), `container_globs` (`act-*`), `network_names` (`miu-ci`), `volume_globs` (`act-CI-*`), `paths` (`/srv/miu-data`, `/srv/miu-releases`, `/opt/miu`, `/home/miu`).
- **`infisical`**: `compose_projects` (`sandbox-infisical-office`).
- **`xs-emon-design`**: `compose_projects` (`xs-emon-design`), `network_names` (`xs-emon-design_default`), `image_repos` (`xs-emon-design/*`).
- **`xs-rexenv`**: `volume_globs` (`xs-rexenv-*`).

---

## 2. Implementation Waves (Batch 5 — Zero Protocol Bump, Protocol 30 Unchanged)

### Worker 5A — `keep_set` Host-Local Orphan Sweepers
**Files:** `sandbox/resources/keepset/{evidence,policy,apply,routine}.py`, `docs/resource-monitoring.md`, `tests/test_keepset_orphan_sweepers.py`
- Add 4 deny-by-default, idle-window-gated, revalidated, manifest-logged sweepers to `keep_set` (previewable via `--routine-preview`, selectively applicable via `--routine-apply-preview`, automatic in `--routine-run`):
  1. `admission_lock:<path>`: stale `.sandbox-admission-<32hex>.lock` files in `deploy-src/` where `O_NOFOLLOW` regular file owned by uid, `mtime > idle_window`, hash matches no existing `deploy-src` entry, and `fcntl.flock(LOCK_EX | LOCK_NB)` succeeds + `(st_dev, st_ino)` verified before `os.unlink` under lock.
  2. `orphan_wp_dir:<path>`: unregistered `runtime/wp-*` directories not in `runtime/registry.json` (unreadable registry keeps all), no container bind-mount/cwd, no process cwd/fd, not pinned, `mtime > idle_window`, removed descriptor-safely (`O_NOFOLLOW`, mount-checked, `sudo -n python3 -I` retry for container-written files).
  3. `orphan_follow_work:<path>`: `runtime/hosting/follow/work/<name>` directories with no matching `follows/<name>.json` (unreadable `follows/` keeps all), no follow lock held, no container/process reference, not pinned, `mtime > idle_window`, descriptor-safe removal.
  4. `expired_plan:<path>`: regular JSON files under `runtime/resource-plans/` whose `expires_at` is past (or `mtime > 7d`), unlinked with `O_NOFOLLOW`.

### Worker 5B — Bounded `job-retention` & Legacy `runtime/jobs/workspaces/` Pruning in Scheduled Routine
**Files:** `sandbox/resources/cleanup_routine/run.py`, `sandbox/jobs/` (only if needed for legacy workspace sweep helper), `tests/test_routine_job_retention.py`
- Wire a bounded, fail-safe post-cleanup pass into `cleanup_routine/run.py` (runs in both legacy spec 057 and `keep_set` modes):
  - Calls `job_service.retention_sweep(retention_days=..., limit=...)` within a bounded batch/time budget so expired terminal `<job_id>/` directories are pruned incrementally every night without starving or failing the main routine.
  - Prunes retired legacy `runtime/jobs/workspaces/<entry>` directories that have no active/queued job reference, no lease/pin, and `mtime > retention_days` (safe `O_NOFOLLOW` removal).
  - Records summary counts under `job_retention` in the routine run record.

### Worker 5C — Teardown Leak Prevention (`follow` work dir + disposable Compose `-v` / `--rm`)
**Files:** `sandbox/hosting/follow/{apply,store}.py`, `sandbox/hosting/destroy.py`, `sandbox/core/_docker.py`, `tests/test_teardown_volume_and_follow_hygiene.py`
- Ensure `host follow remove` / teardown cleans `runtime/hosting/follow/work/<name>` safely (never leaving orphan clones like `work/xsn`).
- Audit disposable teardown paths (`destroy.py`, `_docker.py` destroy/delete/ephemeral runs — never `sb down`, which preserves user DB volumes!) to ensure `-v` / `--rm` is passed so Sandbox stops leaking anonymous Docker volumes.

---

## 3. Verification, Rollout & `xspeed-dev` Remediation
1. Run combined targeted tests (`test_keepset_orphan_sweepers`, `test_routine_job_retention`, `test_teardown_volume_and_follow_hygiene`, `test_keepset_safety_boundaries`, `test_keepset_cli`, `test_cleanup_routine_cli`, `test_remote_runtime_protocol_shapes`, `test_architecture_boundaries`).
2. Commit & push to `t3/audit-agent-turn-efficiency` and `origin/latest`.
3. Confirm `active_jobs == 0` on `xspeed-dev`, migrate `xspeed-dev`, and fast-forward local `/Users/alim/.local/share/sandbox/clients/latest`.
4. Add `resources.cleanup_policy` (`mode: keep_set`, `idle_window: 24h`, `build_cache_cap: 10GB`, `dedicated: true`, verified `cotenants`) to `xspeed-dev`'s `~/sandbox/sandbox.local.yml` (backing up first).
5. Run `sb resources routine --routine-preview --json` on `xspeed-dev`, inspect EVERY planned removal category to confirm zero false positives (zero active stacks, zero co-tenants, zero uncommitted work).
6. Run `sb resources routine --routine-run --json` on `xspeed-dev`, verify before/after disk space (`df -h`, `docker system df`, `deploy-src`, `runtime`), verify expired stack `gs` reaped cleanly, and verify all active hosted stacks + `sandbox-web.service` + `sandbox-mcp-remote.service` remain healthy.
