// The dialog lives outside the routed content, so a poll cannot replace a reviewed plan.
import { esc } from "../dom";
import { postRemoteCleanup } from "../api";
import { remoteLabel } from "../state";
import { toast } from "../ui/toast";
import { formatResourceBytes as bytes } from "./remote";
import type { CleanupApplyResult, CleanupPlanResult, CleanupRefused, CleanupTier } from "../types";

let activeDialog: HTMLDialogElement | null = null;

const TIER_INFO: Record<CleanupTier, { label: string; desc: string }> = {
  safe: { label: "Safe", desc: "Expired and finished-idle workspaces plus orphaned volumes." },
  tmp: { label: "Temporary", desc: "Safe targets plus temporary scratch directories." },
  all: { label: "All expired", desc: "Includes temporary targets, expired one-shot base checkouts and stopped expired workspaces." },
};

function createDialog(title: string) {
  activeDialog?.close();
  const dialog = document.createElement("dialog");
  dialog.className = "ops-cleanup-dialog";
  dialog.setAttribute("aria-labelledby", "cleanup-dialog-heading");
  dialog.innerHTML = `<div class="ops-cleanup-dialog-inner">
    <header class="ops-section-heading"><h2 id="cleanup-dialog-heading">${esc(title)}</h2>
      <button type="button" class="ops-button" data-close autofocus>Close</button>
    </header>
    <div data-body class="ops-dialog-body"></div>
  </div>`;
  const close = dialog.querySelector<HTMLButtonElement>("[data-close]")!;
  const body = dialog.querySelector<HTMLElement>("[data-body]")!;
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener("close", () => {
    dialog.remove();
    if (activeDialog === dialog) activeDialog = null;
  }, { once: true });
  document.body.appendChild(dialog);
  activeDialog = dialog;
  dialog.showModal();
  return { dialog, body, close };
}

function tierOptions(current: CleanupTier, busy: boolean): string {
  const tiers = ["safe", "all"] as const;
  return `<div class="ops-tier-options">
    <div role="group" aria-label="Cleanup tier">${tiers.map(tier =>
      `<button type="button" class="ops-button" aria-pressed="${tier === current}" data-tier="${tier}"${busy ? " disabled" : ""}>${TIER_INFO[tier].label}</button>`,
    ).join("")}</div>
    <p class="ops-muted">${TIER_INFO[current].desc}</p>
  </div>`;
}

function stat(label: string, value: string | number): string {
  return `<div class="ops-stat"><dt class="ops-stat-label">${label}</dt><dd class="ops-stat-value">${esc(value)}</dd></div>`;
}

function renderFailure(result: CleanupRefused): string {
  return `<div role="alert" class="ops-notice ops-notice--error"><p>${esc(result.message)}</p><code>${esc(result.code)}</code></div>
    <div class="ops-dialog-actions"><button type="button" data-rescan class="ops-button">Retry scan</button></div>`;
}

function canApply(plan: CleanupPlanResult): boolean {
  return plan.deployment_inventory_complete && plan.engine_complete && plan.candidate_count > 0;
}

function renderPlanView(plan: CleanupPlanResult, busy: boolean): string {
  const missing = [
    !plan.deployment_inventory_complete ? "deployment inventory" : "",
    !plan.engine_complete ? "container engine" : "",
  ].filter(Boolean);
  const skipped = Object.entries(plan.skipped_reasons || {});
  const rows = plan.candidates.map(item => `<tr>
    <td><code class="ops-break">${esc(item.display_name)}</code></td>
    <td>${esc(item.class)}</td><td>${esc(item.reason)}</td><td>${esc(bytes(item.bytes))}</td>
  </tr>`).join("");

  return `<dl class="ops-stats ops-plan-stats">
    ${stat("Estimated reclaimable", bytes(plan.estimated_reclaimable_bytes))}
    ${stat("Candidates", plan.candidate_count)}
    ${stat("Protected / skipped", plan.skipped_count)}
    ${stat("Inventory", plan.inventory_status)}
  </dl>
  ${missing.length ? `<div role="alert" class="ops-notice">Cleanup requires a complete scan. Incomplete checks: ${missing.join(", ")}.</div>` : ""}
  ${plan.unmeasured_count > 0 ? `<p class="ops-muted">${esc(plan.unmeasured_count)} entries with unknown sizes were kept. A full rescan refreshes the folder index.</p>` : ""}
  ${rows ? `<div class="ops-panel ops-table-scroll" tabindex="0" role="region" aria-label="Cleanup candidates">
    <table class="ops-table"><thead><tr>
      <th scope="col">Target</th><th scope="col">Class</th><th scope="col">Reason</th><th scope="col">Size</th>
    </tr></thead><tbody>${rows}</tbody></table>
  </div>${plan.candidates_truncated ? `<p class="ops-muted">Showing ${plan.candidates.length} of ${esc(plan.candidate_count)} candidates.</p>` : ""}`
    : '<p class="ops-muted">No eligible targets in this tier.</p>'}
  ${skipped.length ? `<details class="ops-skipped"><summary>Skipped reasons</summary><ul>
    ${skipped.map(([reason, count]) => `<li>${esc(reason.replace(/_/g, " "))} (${esc(count)})</li>`).join("")}</ul></details>` : ""}
  <div class="ops-dialog-actions">
    <button type="button" data-rescan class="ops-button"${busy ? " disabled" : ""}>Re-scan</button>
    <button type="button" data-apply class="ops-button ops-button--danger"${busy || !canApply(plan) ? " disabled" : ""}>
      ${busy ? "Cleaning…" : `Confirm cleanup · ${esc(bytes(plan.estimated_reclaimable_bytes))}`}
    </button>
  </div>
  ${busy ? '<p role="status" class="ops-muted">Applying the reviewed cleanup plan…</p>' : ""}`;
}

function renderApplyResult(result: CleanupApplyResult): string {
  const tone = result.failed_count > 0 || result.budget_exhausted ? "" : " ops-notice--success";
  return `<div role="status" class="ops-notice${tone}">
      <strong>Cleanup ${esc(result.status)} · ${esc(bytes(result.observed_reclaimed_bytes))} reclaimed</strong>
      <p>Removed ${esc(result.removed_count)} · skipped ${esc(result.skipped_count)} · already absent ${esc(result.already_absent_count)} · failed ${esc(result.failed_count)}${result.budget_exhausted ? " · budget exhausted" : ""}</p>
    </div>
    <div class="ops-dialog-actions"><button type="button" data-rescan class="ops-button">Scan again</button></div>`;
}

export function openCleanup(remote: string, onCleaned: (remote: string) => void): void {
  const { dialog, body, close } = createDialog(`Clean up storage · ${remoteLabel(remote)}`);
  let currentTier: CleanupTier = "safe";
  let currentPlan: CleanupPlanResult | null = null;
  let busy = false;

  const paint = (content: string): void => {
    body.innerHTML = tierOptions(currentTier, busy) + content;
  };

  // Replacing the plan swaps out its controls. Give keyboard users a stable
  // place while the request runs, then resume at the action that initiated it.
  const holdFocus = (): boolean => {
    if (!body.contains(document.activeElement)) return false;
    close.focus();
    return true;
  };
  const resumeFocus = (restore: boolean, selector: string): void => {
    if (restore && document.activeElement === close)
      body.querySelector<HTMLButtonElement>(selector)?.focus();
  };

  const loadPlan = async (focus = "[data-rescan]"): Promise<void> => {
    const restore = holdFocus();
    busy = true;
    currentPlan = null;
    paint(`<p role="status" class="ops-muted">Scanning eligible storage for the ${esc(TIER_INFO[currentTier].label)} tier…</p>`);
    const result = await postRemoteCleanup({ action: "plan", remote, tier: currentTier });
    if (!dialog.open) return;
    busy = false;
    if (result.ok) {
      currentPlan = result;
      paint(renderPlanView(result, false));
    } else {
      paint(renderFailure(result));
    }
    resumeFocus(restore, focus);
  };

  const runApply = async (plan: CleanupPlanResult): Promise<void> => {
    const restore = holdFocus();
    busy = true;
    currentPlan = null;
    paint(renderPlanView(plan, true));
    const result = await postRemoteCleanup({ action: "apply", remote, tier: plan.tier, plan_id: plan.plan_id, confirm: true });
    if (result.ok) {
      toast(`Reclaimed ${bytes(result.observed_reclaimed_bytes)} (${result.removed_count} removed)`, "ok");
      onCleaned(remote);
    } else {
      toast(`Cleanup failed: ${result.message}`, "err");
    }
    if (!dialog.open) return;
    busy = false;
    paint(result.ok ? renderApplyResult(result) : renderFailure(result));
    resumeFocus(restore, "[data-rescan]");
  };

  body.addEventListener("click", event => {
    if (busy || !(event.target instanceof Element)) return;
    const button = event.target.closest("button");
    const tier = button?.dataset.tier;
    if ((tier === "safe" || tier === "all") && tier !== currentTier) {
      currentTier = tier;
      void loadPlan(`[data-tier="${tier}"]`);
    } else if (button?.hasAttribute("data-rescan")) {
      void loadPlan();
    } else if (button?.hasAttribute("data-apply") && currentPlan && canApply(currentPlan)) {
      void runApply(currentPlan);
    }
  });

  void loadPlan();
}
