// Custom styled <select> replacement. opts: [{v,label}]. Searchable when >8.
// The pick callback is registered by id.

import { esc } from "../dom";

export interface CselOpt { v: string; label: string }

let seq = 0;
const callbacks = new Map<string, (v: string) => void>();

export function nextCselId(): string { return "mcsel" + (++seq); }

export function csel(
  id: string,
  opts: CselOpt[],
  value: string,
  onPick: (v: string) => void,
  disabled?: boolean,
  fullWidth?: boolean,
): string {
  const cur = opts.find((o) => o.v === value);
  const label = cur ? cur.label : (opts[0] ? opts[0].label : "");
  callbacks.set(id, onPick);
  const dis = disabled ? "opacity-50 pointer-events-none" : "";
  const wrapW = fullWidth ? "block w-full" : "inline-block";
  const ctrlW = fullWidth ? "w-full" : "w-48";
  return `<div class="relative ${wrapW}" data-csel="${esc(id)}">
    <button type="button" data-csel-toggle ${disabled ? "disabled" : ""}
      class="${ctrlW} flex items-center gap-2 px-2.5 py-1.5 rounded border border-brdin
      dark:border-neutral-700 bg-app dark:bg-neutral-900 text-[13px] text-left ${dis}">
      <span class="truncate flex-1" data-csel-label>${esc(label)}</span>
      <svg class="w-3.5 h-3.5 text-neutral-400 shrink-0" viewBox="0 0 24 24" fill="none">
        <path d="M6 9l6 6 6-6" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>
    </button>
    <div data-csel-pop class="hidden absolute z-[60] mt-1 ${ctrlW} max-h-64 overflow-auto rounded-lg
      border border-brd dark:border-neutral-700 bg-app dark:bg-card-dark shadow-xl py-1">
      ${opts.length > 8 ? `<input data-csel-search placeholder="Search…"
        class="w-[calc(100%-12px)] mx-1.5 mb-1 px-2 py-1 rounded border border-brdin dark:border-neutral-700
        bg-app dark:bg-neutral-900 text-[12.5px] outline-none focus:border-accent">` : ""}
      <div data-csel-list>
        ${opts.map((o) => `<button type="button" data-v="${esc(o.v)}" data-search="${esc(o.label.toLowerCase())}"
          class="w-full text-left px-3 py-1.5 text-[13px] hover:bg-neutral-100 dark:hover:bg-neutral-800
          ${o.v === value ? "text-accent dark:text-blue-400 font-medium" : "text-neutral-700 dark:text-neutral-300"}">
          ${esc(o.label)}</button>`).join("")}
      </div>
    </div></div>`;
}

function cselToggle(select: HTMLElement): void {
  const pop = select.querySelector("[data-csel-pop]");
  if (!pop) return;
  document.querySelectorAll("[data-csel-pop]").forEach((p) => {
    if (p !== pop) p.classList.add("hidden");
  });
  pop.classList.toggle("hidden");
  if (!pop.classList.contains("hidden")) {
    const search = pop.querySelector<HTMLInputElement>("[data-csel-search]");
    if (search) { search.value = ""; cselFilter(select, search); search.focus(); }
  }
}

function cselPick(select: HTMLElement, button: HTMLButtonElement): void {
  const { csel: id } = select.dataset;
  const { v } = button.dataset;
  if (id === undefined || v === undefined) return;
  select.querySelector("[data-csel-pop]")?.classList.add("hidden");
  const label = select.querySelector("[data-csel-label]");
  if (label) label.textContent = button.textContent?.trim() ?? "";
  callbacks.get(id)?.(v);
}

function cselFilter(select: HTMLElement, search: HTMLInputElement): void {
  const q = search.value.toLowerCase();
  select.querySelectorAll<HTMLButtonElement>("[data-csel-list] button").forEach(button => {
    button.style.display = (button.dataset.search || "").includes(q) ? "" : "none";
  });
}

export function initCsel(...roots: HTMLElement[]): void {
  for (const root of roots) {
    root.addEventListener("click", event => {
      if (!(event.target instanceof Element)) return;
      const button = event.target.closest<HTMLButtonElement>("button[data-csel-toggle], [data-csel-list] button[data-v]");
      const select = button?.closest<HTMLElement>("[data-csel]");
      if (!button || !select || select.querySelector("button[data-csel-toggle]:disabled")) return;
      if (button.hasAttribute("data-csel-toggle")) cselToggle(select);
      else cselPick(select, button);
    });
    root.addEventListener("input", event => {
      const search = event.target;
      if (!(search instanceof HTMLInputElement) || !search.hasAttribute("data-csel-search")) return;
      const select = search.closest<HTMLElement>("[data-csel]");
      if (select) cselFilter(select, search);
    });
  }
  document.addEventListener("click", (e) => {
    if (!(e.target as HTMLElement)?.closest?.("[data-csel]"))
      document.querySelectorAll("[data-csel-pop]").forEach((p) => p.classList.add("hidden"));
  });
}
