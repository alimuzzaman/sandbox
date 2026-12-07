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
| 6 | Two dev instances | Conditional legacy-root lookup defect identified; applicability to the pair is unproved. Standard inventory lacks the full identity projection. Establish supported metadata and handle ambiguity safely; no adoption, migration or deletion from display names. |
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
- [ ] Resolve items 6 and 7 from supported current evidence, preserving unknown and ambiguous identities.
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
| 6 Two dev instances | Still open | No commit resolves the conditional legacy-root lookup or adds the identity projection; ambiguity handling unproved |
| 7 Lifetime inventory | Fix shipped, cause confirmation open | `c15fad532` (observe retained jobs), `edf741a1e` (lifetime rows); no saved current-host diagnostic proves the original symptom gone |

Checklist items still open after this audit:

- Browser inspection of the web workflows and responsive layout: no recorded evidence.
- Items 6 and 7 from current evidence: item 6 open, item 7 needs a bounded current diagnostic.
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
