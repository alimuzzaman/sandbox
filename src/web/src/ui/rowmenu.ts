// Per-row "⋯ more actions" popover for the sidebar instance list. One menu is
// open at a time, anchored to the row's kebab button.

import { esc } from "../dom.ts";
import type { InstanceAction } from "../actions";

export interface RowMenuItem {
  label: string;
  action: InstanceAction;
  icon?: string;         // optional inline SVG
  danger?: boolean;      // red styling (Delete)
  disabled?: boolean;
}

// Action markup is shared by all rows with the same menu items.
export function createRowMenu(items: RowMenuItem[]): (instance: string) => string {
  const rows = items.map((it) => {
    const dis = it.disabled ? "opacity-40 pointer-events-none" : "";
    const color = it.danger
      ? "text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/40"
      : "text-neutral-700 dark:text-neutral-200 hover:bg-neutral-100 dark:hover:bg-neutral-800";
    return `<button type="button" ${it.disabled ? "disabled" : ""}
      data-rowmenu-action="${it.action}"
      class="w-full flex items-center gap-2.5 px-3 py-1.5 text-[13px] text-left ${color} ${dis}">
      ${it.icon ? `<span class="w-3.5 h-3.5 grid place-items-center shrink-0 opacity-70">${it.icon}</span>` : ""}
      <span class="flex-1">${esc(it.label)}</span></button>`;
  }).join("");

  return instance => {
    const name = esc(instance);
    return `<span class="relative shrink-0" data-rowmenu="rm-${name}" data-instance="${name}">
    <button type="button" title="More actions" aria-label="More actions"
      data-rowmenu-toggle
      class="w-6 h-6 grid place-items-center rounded text-neutral-500 dark:text-neutral-400
      hover:bg-neutral-200 dark:hover:bg-neutral-700 hover:text-neutral-900 dark:hover:text-neutral-100">
      <svg class="w-4 h-4" viewBox="0 0 24 24" fill="currentColor">
        <circle cx="12" cy="5" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="12" cy="19" r="1.6"/></svg>
    </button>
    <div data-rowmenu-pop class="hidden absolute right-0 z-[60] mt-1 min-w-[10rem] py-1
      rounded-lg border border-brd dark:border-neutral-700 bg-app dark:bg-card-dark shadow-xl">
      ${rows}</div></span>`;
  };
}

function rowMenuClose(): void {
  document.querySelectorAll("[data-rowmenu-pop]")
    .forEach((p) => p.classList.add("hidden"));
}

export function initRowMenu(list: HTMLElement, runAction: (instance: string, action: string) => void): void {
  list.addEventListener("click", event => {
    if (!(event.target instanceof Element)) return;
    const button = event.target.closest<HTMLButtonElement>("button[data-rowmenu-toggle], button[data-rowmenu-action]");
    const menu = button?.closest<HTMLElement>("[data-rowmenu]");
    if (!button || !menu) return;
    // Menu controls sit inside the row link. Cancel both native navigation
    // and the document-level router before dispatching the action.
    event.preventDefault();
    event.stopPropagation();
    if (button.matches(":disabled")) return;
    if (button.hasAttribute("data-rowmenu-toggle")) {
      const pop = menu.querySelector("[data-rowmenu-pop]");
      const wasOpen = pop && !pop.classList.contains("hidden");
      rowMenuClose();
      if (!wasOpen) pop?.classList.remove("hidden");
      return;
    }
    rowMenuClose();
    const { instance } = menu.dataset;
    const { rowmenuAction } = button.dataset;
    if (instance !== undefined && rowmenuAction) runAction(instance, rowmenuAction);
  });
  document.addEventListener("click", (e) => {
    if (!(e.target as HTMLElement)?.closest?.("[data-rowmenu]")) rowMenuClose();
  });
}
