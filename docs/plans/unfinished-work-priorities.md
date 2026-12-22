# Active stack work

Updated 2026-11-12. The user requires all seven items and the Sandbox web workflow
work to be integrated, merged and deployed. No task is complete merely because a
helper returned. Broad cleanup, reset and instance deletion remain out of scope.

The approved exact v4 lease recovery completed once with all preservation checks
passing. The subsequent CFE v6 actual apply failed with publication outcome unknown;
its original job, delivery and potential writer state remain preserved. No further
apply retry or lease cleanup is authorized by this status. The assembled Sandbox
candidate is not yet merged, deployed or accepted at runtime.

| Item | Work | Current state |
| --- | --- | --- |
| 1 | Server-panel Share this stack / Live links | Locally integrated. Loader, token length, journal capacity, plain-list recovery and session-preflight authorization findings addressed in source; Sol and Astra source passes returned. Final assembled checks and runtime acceptance remain open. |
| 2 | Full stack-page access | Runtime, fanout, WordPress and UI source integrated. Parent-bound inbox sessions, streaming/tunnel rechecks and safe structured sign-in refusals addressed. Complete the remaining controller-fanout cleanup review and assembled acceptance. |
| 3 | Proven no-effect refusal recovery | Setup base 8b6755b plus local correction retaining ordinary-mode refusal JSON on stdout. Sol finding addressed; Astra source review found no further blocker. Tests, merge and deployment remain open. |
| 4 | One repair deadline | Local source uses one monotonic budget and retains initial timeout output as diagnostics, never a complete result. Sol findings addressed; Astra source review returned. Tests, merge and deployment remain open. |
| 5 | Panel overhead | Source implementation integrated: derive recorded Mailpit upstreams once, skip helper when empty, filter before certificate reads, use one public-certificate query. Source-reviewed local Sandbox commit ba40a57; not deployed and no runtime speed claim. |
| 6 | Two dev instances | Fixed in source on `t3/audit-agent-turn-efficiency` (uncommitted when written): `sb instances` rows carry `root`, `status`, `is_default` and `registered`; `running` is null when not probed; `registry_find_instance` returns no owner for a shared name and `sb instance delete` refuses it. No adoption, migration or deletion from display names. Commit and deploy remain open. |
| 7 | Lifetime inventory | Source review confirms cache retry and the need to preserve remote-only lifetime rows. No functional fix justified from saved evidence. Obtain bounded current diagnostics after host handback and resolve the actual cause. |

## Completion checklist

- [x] Collect all seven Sol medium task reports.
- [x] Integrate the reported sharing, inbox and repair-wrapper source fixes.
- [x] Integrate the exact 063afde..10175ec writer-refusal delta without overwriting concurrent edits.
- [x] Complete the first Astra web UI/UX source pass for stack access, confirmations and navigation.
- [x] Address controller fanout uncertainty in source and receive an Astra source review; contain its P2 acknowledgement-persistence failure.
- [x] Implement create drafts, guarded actions, retained unconfirmed outcomes and bounded receipt observation in source.
- [ ] Inspect the completed web workflows and responsive behavior in the browser.
- [x] Implement explicit server-owned delivery inspection and receive independent Astra source acceptance.
- [x] Implement independent rendered backing and guarded repair; receive Astra r3 source acceptance. Dynamic crash and Git compatibility checks remain open.
- [ ] Resolve items 6 and 7 from supported current evidence, preserving unknown and ambiguous identities. (Item 7 closed; item 6 fixed in source with `tests/test_instances_identity_projection.py`, not yet committed or deployed.)
- [x] Receive exact recovery refusal, unchanged-state terminal readback and host handback from the existing owner.
- [x] Establish complete ceased-writer visibility and finish the approved exact lease recovery, preserving all other leases and original job/delivery.
- [ ] Review the final assembled source and record all required gates in the user's deployment-first execution order.
- [ ] Commit and merge the completed Sandbox and setup work through their permitted non-main branches.
- [ ] Deploy exact merged revisions through the supported lifecycle and existing owner.
- [ ] Verify sharing, revoke/recovery, WordPress/inbox access, UI workflows, repair budget, inventory and installed revision evidence.
- [ ] Record exact merged/deployed SHAs, gate results, browser/runtime evidence and remaining limits before declaring completion.

The helper census has a known floor of 46, with earlier roots still being
reconciled. The user approved continuing above the soft ceiling and resolving
blockers autonomously. Track every additional helper and retain the hard ceiling;
do not reset the count or create duplicate ownership.

The Tailnet implementation and web workflow source workers are terminal. Root owns
integration and acceptance preparation. The existing release owner owns local
CFE writer diagnosis; no host window is currently granted. Spec Kit is explicitly
disabled by the user for this work. JS and CSS packaging succeeded; this does not
establish functional, visual or deployment acceptance.

Acceptance preparation includes a static inventory of 93 top-level commands and
27 family-level checks in the scratch reports. This is an initial coverage map,
not proof that every command supports a remote selector or has passed acceptance.
The candidate and cached origin/latest diverge by 84 and 6 commits respectively;
final integration must preserve the upstream short-link changes as well as the
assembled candidate. Refresh remote refs before the actual merge.

The user explicitly approved server-panel create/revoke for anyone admitted to the
Tailnet panel, constrained by the current per-stack agent_mint opt-in. No additional
operator login is required. Preserve the existing request admission and require the
applied declaration at effect time. This does not identify a named person or approve
the paused generic URL/network authority work.

No links have been minted/revoked or new candidate code deployed for these seven
items. Source reviews and whitespace checks do not establish tests, installed
behavior, visual quality, merged state or runtime acceptance. Tests and runtime
acceptance follow the agreed code-review/deploy sequence and exclusive host custody.

Evidence:
- /Users/alim/Sites/git/.scratch/sandbox/stack-share-owner-seam.txt
- /Users/alim/Sites/git/.scratch/xspeed-dev-setup/stack-repair-items3-4.txt
- /Users/alim/Sites/git/.scratch/sandbox/stack-panel-item5.txt
- /Users/alim/Sites/git/.scratch/sandbox/stack-items6-7-diagnosis.txt

CFE delivery, runtime secret uptake and original-operation recovery remain with
their existing owners. Miu baseline/reset and other larger features are separate,
not silently added to these seven stack items.

## `sb host stack down` gaps (2026-12-22)

- `down` can read `active` just before the nightly cleanup marks the stack, so both tear down the same stack.
  Fix: hold the host reclaim guard from before that read until the teardown ends.
- A queued `down` can remove a newer stack with the same name.
  Fix: bind the request to `target_binding.incarnation`, for `--here` too, and look up the retained request before reading the live stack.

## Status Audit (2026-12-07)

Read-only check of this plan against `origin/latest` = `51934b64d` (also `HEAD`
of the auditing worktree). The text above is kept as the 2026-11-12 record.
"Shipped" means the commit is on `origin/latest` and `origin/main`. "On
xspeed-dev" means the commit is an ancestor of the source revision that host's
control runtime reports (`f6a32f31e`, `sb remote service status`, runtime
revision `mismatch` but protocol `compatible`). No browser or runtime acceptance
was repeated for this audit.

| Item | State on 2026-12-07 | Evidence |
| --- | --- | --- |
| 1 Share this stack / live links | Shipped, on xspeed-dev | `82e35c730` (integration), `99ad65c9a` (server-recorded stacks), spec 081 short links in `CLAUDE.md` gotcha 36 |
| 2 Full stack-page access | Shipped, on xspeed-dev | `82e35c730` (`src/web/src/ui/stack-signin.ts`), `de987c8af`, `87f02756e`; `panel_release_missing` guidance added to `src/web/src/api.ts` and rebuilt into `config/sandbox-web.js` on 2026-12-07 |
| 3 No-effect refusal recovery | Shipped in xspeed-dev-setup `origin/main` | `8b6755b`, `28f2cec`, `58e0c99`, `3e8ffd4` (not a Sandbox repo change) |
| 4 One repair deadline | Shipped in xspeed-dev-setup `origin/main` | `8b6755b`, `a14e9ff` (retain refusal receipts within one repair deadline) |
| 5 Panel overhead | Shipped, on xspeed-dev | `ce93e3054` (re-landed form of local `ba40a57`); no runtime speed claim recorded |
| 6 Two dev instances | Pair gone; identity projection fixed in source (not yet committed or deployed) | The `t3-e279acb0-...-master`/`-master-2` pair is in neither inventory. `sb instances --json` now emits `root`, `status`, `is_default`, `registered` and `running: null` when not probed; a duplicated instance name has no owner. Workspace identity is still not projected. See "Items 6 and 7 checks" below |
| 7 Lifetime inventory | Closed | Live `/api/hosting` on xspeed-dev shows `partial_reasons: []`; cause was the server panel fetching a lifetime listing for its own alias, fixed by `335fcd0be` and `00b2c0209` (both on xspeed-dev). See "Items 6 and 7 checks" below |

Checklist items still open after this audit:

- Browser inspection of the web workflows and responsive layout: no recorded evidence.
- Items 6 and 7 from current evidence: item 7 closed; item 6 needs the inventory
  identity fix described below (the original pair no longer exists).
- Final assembled review, merged/deployed SHA record and runtime verification:
  code is merged and xspeed-dev runs `f6a32f31e`, but no acceptance record
  exists for sharing, revoke/recovery, inbox access or the repair budget.

Related finding from the same day: expired stack `gs`
(`sandbox-host-xspeed-hub-gs-sandbox`) failed reap on xspeed-dev with
`route removal failed (exit 72)`. That host has no `caddy` unit
(`LoadState=not-found`), and systemd 255 returns exit 4 from
`systemctl is-active` for a missing unit, which the Caddy route cleanup
treated as unknown. `sandbox/hosting/destroy.py` now accepts exit 4 only when
`systemctl show` confirms `not-found`/`inactive`; the host needs
`sb remote service migrate` before its reaper uses the fix.

### Items 6 and 7 checks (2026-12-07)

Read-only. No state on xspeed-dev was changed, nothing was migrated, and no
secrets or raw registry files were read. Only projected fields are recorded.

**Item 7: closed.**

- Controller: `sb host stack list --remote xspeed-dev --json` returned `ok: true`,
  `remote: xspeed-dev`, no `remote_error`, 25 stacks, 4 targets, 0 invalid,
  0 unclassified (3.5 s).
- Server: `sandbox-web.service` is active (`sb web --host tailscale --port 8780`,
  started 2026-12-07 07:04 UTC). Two `GET /api/hosting` reads a few seconds apart
  returned `ok: true`, `partial_reasons: []`, sources `controller` and
  `this-server`, 3 targets, 18 stacks and 24 lifetime rows. Every lifetime row is
  classified `recorded` (22 from `this-server`, 2 from `controller`).
- Cause of the 2026-11-12 `lifetime_unavailable:xspeed-dev`: the server panel
  treated controller records copied to the server as a remote to list and ran
  `sb host stack list --remote xspeed-dev` on the server itself. The server has no
  registered remotes (`sb remote list` there is empty), and it is the host that
  alias names. `335fcd0be` (2026-11-13) stopped fetching unregistered aliases
  whose targets have an exact server record. `00b2c0209` (2026-11-16) added
  `remotes.discard(server_remote)` in `sandbox/commands/ui_dash.py`, so the
  server never lists itself. Both are ancestors of the installed source revision
  `f6a32f31e`. Tests: `tests/test_web_hosting_api.py`
  (`test_owner_mirrors_do_not_fetch_an_unregistered_controller_alias` and the
  two tests after it).
- Follow-up fix shipped on 2026-12-07: in `sandbox/hosting/panel_lifetime.py`,
  `stack_list_fetcher` now returns a `PENDING` sentinel while an accepted
  durable listing job is still running, and `LifetimeCache` keeps the remote in
  a bounded loading/pending state (preserving any prior valid listing and
  bounding polls by `PENDING_MAX_SECONDS`) instead of flashing
  `lifetime_unavailable:<remote>`. Tests: `tests/test_panel_lifetime_pending.py`
  and `tests/test_panel_lifetime.py`.

**Item 6: original pair gone; identity projection fixed in source.**

- The pair cannot be checked any more. Local `sb instances --json` has 63 rows
  and none starts with `t3-` or contains `e279acb0`. On xspeed-dev it has 3 rows
  (`runner-workspace-1f0da81`, `runner-workspace-df63e3c`,
  `wt-f1-workspace-37a8eec1`), all with no registry owner (`label` and `project`
  are `—`). `sb workspace list --remote xspeed-dev --json` (scoped to this repo's
  project identity) has 1 workspace, `hotfix-proof`, and neither workspace suffix
  `bab72981e71deb` nor `b37f4006682f79` appears.
- Local registry integrity, counted through `sandbox_core.registry_all()` with
  no paths printed: 66 entries, 0 duplicate instance names, 0 non-canonical roots,
  0 keys that differ from `<root>::<label>`, 0 roots with more than one default.
  38 entries name a root that no longer exists on disk; 9 have no
  `instance_incarnation_id` (legacy records, refused for covered creation with
  `instance_identity_legacy`).
- Lookup code today: `ensure_instance` reads `pconf["root"]` (from
  `find_project_root`, `expanduser().resolve()`) and calls
  `registry_get(root, label=label)` (`sandbox/core/_instances.py:1621`).
  `registry_get` (`sandbox_core.py:924`) matches canonical root plus exact label.
  No legacy-root fallback lookup exists in the current source. The remaining
  conditional ambiguity is `registry_find_instance` (`sandbox_core.py:966`),
  which returns the first entry with a given instance name. It is wrong only
  if two entries share a name; `_derive_instance_name` prevents that for new
  records and there are 0 today.
- Identity projection gap (confirmed in source and output):
  `collect_instance_rows` (`sandbox/core/_dash.py:62`) emits `name`, `running`,
  ports, URLs, `domain`, `server`, `mcp_server`, `project` (root basename only),
  `label` and `focus`. It has no `root`, no registry `status`, no
  `is_default`, no incarnation and no workspace identity. `cmd_instances`
  calls it with `probe_runtime=False` (`sandbox/commands/instances_cmd.py:1305`,
  from `0d7f40535`), so `running` is always `false` in `sb instances` output and
  the table shows every instance as stopped. The remote allowlist in
  `list_remote_instances` (`sandbox/core/_remote.py:2072`) accepts `status`,
  which the local command never emits.
- Fix (made in source after this audit, see below): in `collect_instance_rows` add `root`
  (canonical owner root, or `null`), `status` (registry status, or `null` for a
  block with no owner), `is_default` and `registered: true|false`. Emit
  `running: null` when the runtime was not probed. Add the new keys to the
  `public_fields` allowlist in `_remote.py`. Make `registry_find_instance`
  return no owner (or raise) when more than one entry matches, instead of the
  first match. Test: two roots with the same basename and label produce two rows
  with distinct `root`, and a duplicated instance name gives no owner.
- Shipped fix: `collect_instance_rows` (`sandbox/core/_dash.py`) adds `root`,
  `status`, `is_default` (null without an owner) and `registered`, and emits
  `running: null` when `probe_runtime=False`; the `sb instances` table prints
  `? unknown` for that case instead of `stopped`. `registry_find_instance`
  (`sandbox_core.py`) returns None when more than one entry has the name;
  `registry_instance_matches` lists them, `instance_name_taken` still counts a
  shared name as taken, and `sb instance delete` refuses an ambiguous name. The
  remote allowlist in `list_remote_instances` adds `root`, `is_default` and
  `registered`; `login_url` and tokens stay out. No protocol bump: `_remote.py`
  is not a fingerprinted shape source. Tests:
  `tests/test_instances_identity_projection.py`.
