// Rendering: sidebar (always) + the routed detail panel. The view is chosen by
// the current Route (URL), not by stored selection state.

import { $, esc } from "./dom";
import { localHostName, store, thisServer } from "./state";
import { currentRoute, hostContext, instancePath, localHostPath, remoteInstancePath, type Route } from "./router";
import { instanceView } from "./pages/instance";
import { usageView } from "./pages/usage";
import { settingsView } from "./ui/workspace";
import { runsView } from "./pages/runs";
import { hostsView, localHostView, sidebarHostSelector } from "./pages/hosts";
import { createView, captureCreateDraft, initCreateView } from "./pages/create";
import { remoteView, storageView } from "./pages/remote";
import { hostingView } from "./pages/hosting";
import { stackView } from "./pages/stack";
import { notFoundView } from "./pages/notfound";
import { theme } from "./theme";
import { createRowMenu, type RowMenuItem } from "./ui/rowmenu";
import { hostedCountText, navOrder, showBulkActions, type NavKey } from "./ui/hostlabels";
import { activityView } from "./ui/console";
import { detailWriteMode, patchHtml } from "./ui/morph";
import type { Instance } from "./types";

// The instance whose row is highlighted / whose console the term targets.
export function activeInstanceName(): string | null {
  const r = currentRoute();
  if (r.page === "instance") return r.name;
  return null;
}

// 14px inline icons for the row-action menu — same stroke style as the app.
const I = {
  play: `<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>`,
  stop: `<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1.5"/></svg>`,
  restart: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>`,
  admin: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 5h5v5"/><path d="M19 5l-8 8"/><path d="M19 13v5a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5"/></svg>`,
  term: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 7l4 4-4 4"/><path d="M12 15h6"/></svg>`,
  snapshot: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 4h-5L8 6H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-3z"/><circle cx="12" cy="13" r="3"/></svg>`,
  restore: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 9-9 9 9 0 0 0-6.7 3L3 8"/><path d="M3 3v5h5"/></svg>`,
  trash: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/></svg>`,
};

// Sidebar action menus have two variants, gated by running state.
function rowMenuItems(running: boolean): RowMenuItem[] {
  const items: RowMenuItem[] = [
    running
      ? { label: "Stop", icon: I.stop, action: "stop" }
      : { label: "Start", icon: I.play, action: "start" },
    { label: "Restart", icon: I.restart, action: "restart", disabled: !running },
    { label: "Open admin", icon: I.admin, action: "admin", disabled: !running },
    { label: "Console", icon: I.term, action: "console", disabled: !running },
    { label: "Snapshot", icon: I.snapshot, action: "snapshot" },
    { label: "Restore…", icon: I.restore, action: "restore" },
  ];
  // Every instance is a per-project instance and can be deleted.
  items.push({ label: "Delete", icon: I.trash, action: "delete", danger: true });
  return items;
}
const runningRowMenu = createRowMenu(rowMenuItems(true));
const stoppedRowMenu = createRowMenu(rowMenuItems(false));

function listItem(r: Instance): string {
  const sel = r.name === activeInstanceName();
  const dot = r.running ? "bg-emerald-500" : "bg-neutral-300 dark:bg-neutral-600";
  const b = store.busy[r.name];
  const menu = r.running ? runningRowMenu : stoppedRowMenu;

  // While an action is in flight, the spinner replaces the ⋯ menu trigger.
  const tail = b
    ? `<svg class="spin ml-auto w-3.5 h-3.5 text-neutral-400 shrink-0" viewBox="0 0 24 24" fill="none">
        <circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="3" stroke-dasharray="42" stroke-linecap="round"/></svg>`
    : `<span class="ml-auto transition-opacity ${sel ? "opacity-100" : "opacity-0 group-hover:opacity-100"}">
        ${menu(r.name)}</span>`;

  return `<a href="${instancePath(r.name)}" data-link class="group w-full text-left px-3 py-2 rounded
     flex items-center gap-2.5 text-[13.5px] ${sel ? "bg-white dark:bg-neutral-800 shadow-sm" : "hover:bg-neutral-100 dark:hover:bg-neutral-800/60"}">
     <span class="w-2 h-2 rounded-full ${dot} shrink-0"></span>
     <span class="truncate ${sel ? "font-medium text-neutral-900 dark:text-neutral-50" : "text-neutral-700 dark:text-neutral-300"}">${esc(r.name)}</span>
     ${tail}</a>`;
}

function remoteListItem(host: string, name: string, running: boolean): string {
  const route = currentRoute();
  const selected = route.page === "remote-instance" && route.name === host && route.instance === name;
  return `<a href="${remoteInstancePath(host, name)}" data-link class="group flex w-full items-center gap-2.5 rounded px-3 py-2 text-left text-[13.5px] ${selected ? "bg-white font-medium text-neutral-900 shadow-sm dark:bg-neutral-800 dark:text-neutral-50" : "text-neutral-700 hover:bg-neutral-100 dark:text-neutral-300 dark:hover:bg-neutral-800/60"}">
    <span class="h-2 w-2 shrink-0 rounded-full ${running ? "bg-emerald-500" : "bg-neutral-300 dark:bg-neutral-600"}"></span><span class="truncate">${esc(name)}</span><span class="ml-auto text-[10px] text-neutral-400">remote</span></a>`;
}

const groupLabel = (label: string): string =>
  `<div class="px-3 pb-1 pt-2 text-[10px] font-semibold uppercase tracking-wide text-neutral-400">${esc(label)}</div>`;

function remoteItems(host: string): string {
  const data = store.remote[host];
  if (!data) return `<div class="px-3 py-3 text-[11px] text-neutral-400">${store.remoteBusy[host] ? "Loading remote inventory…" : "Remote inventory unavailable. Open the host to refresh."}</div>`;
  const rows = data.instances?.rows || [];
  const warning = !data.ok || data.evidence_status !== "complete"
    ? '<div class="px-3 py-2 text-[11px] text-amber-600">Inventory is incomplete; missing rows do not prove absence.</div>' : "";
  return warning + (rows.length ? rows.map(row => remoteListItem(host, row.name, row.running)).join("")
    : `<div class="px-3 py-3 text-[11px] text-neutral-400">${warning ? "No instance rows available" : "No remote instances reported"}</div>`);
}

const NAV_ICON: Record<NavKey, string> = {
  settings: '<path d="M4 7h7m4 0h5M4 17h3m4 0h9"/><circle cx="13" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
  runs: '<path d="M6 4v16l13-8z"/>',
  overview: `<path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z"/>`,
  hosting: `<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>`,
  instances: `<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8M12 17v4"/>`,
  usage: `<path d="M12 3a9 9 0 1 0 9 9h-9z"/><path d="M15 3.5A9 9 0 0 1 20.5 9H15z"/>`,
};

// Primary sections under the host picker.
function primaryNav(route: Route): string {
  const server = thisServer();
  const hosted = server ? store.remote[server.name]?.hosted_targets : undefined;
  const dev = store.data.instances;
  const devRunning = dev.filter(item => item.running).length;
  const hostedText = hostedCountText(hosted?.total, hosted?.running);
  const items: Record<NavKey, { href: string; label: string; active: boolean; badge: string; title: string; live?: boolean }> = {
    overview: { href: "/", label: "Overview", active: route.page === "home", badge: "", title: "All hosts at a glance" },
    runs: { href: "/runs", label: "Runs", active: route.page === "runs", badge: "", title: "Durable jobs and output" },
    hosting: { href: "/hosting", label: "Stacks & sites", active: route.page === "hosting" || route.page === "stack",
      badge: hosted?.total ? String(hosted.total) : "", title: hostedText || "Stacks and hosted sites", live: !!hosted?.total },
    instances: { href: localHostPath(), label: "Dev instances",
      active: route.page === "local-host" || route.page === "instance" || route.page === "create",
      badge: dev.length ? `${devRunning}/${dev.length}` : "", title: dev.length ? `${devRunning} of ${dev.length} running` : "Sandbox dev instances" },
    usage: { href: "/usage", label: "Usage & feedback", active: route.page === "usage", badge: "", title: "Local agent usage and feedback counts" },
    settings: { href: "/settings", label: "Settings", active: route.page === "settings", badge: "", title: "Appearance and connections" },
  };
  return navOrder(!!server).map(key => {
    const item = items[key];
    const tone = item.active
      ? "bg-white font-medium text-neutral-900 shadow-sm dark:bg-neutral-800 dark:text-neutral-50"
      : "text-neutral-600 hover:bg-neutral-200/60 dark:text-neutral-300 dark:hover:bg-neutral-800/60";
    const badge = item.badge ? `<span class="ml-auto rounded-md px-1.5 text-[11px] tabular-nums ${item.live
      ? "bg-emerald-50 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
      : "bg-neutral-200/70 text-neutral-600 dark:bg-neutral-800 dark:text-neutral-300"}">${esc(item.badge)}</span>` : "";
    return `<a href="${item.href}" data-link data-key="nav-${key}" title="${esc(item.title)}" ${item.active ? 'aria-current="page"' : ""} class="flex w-full items-center gap-2.5 rounded px-3 py-2 text-left text-[13px] ${tone}">
      <svg aria-hidden="true" class="h-4 w-4 shrink-0 opacity-70" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${NAV_ICON[key]}</svg>
      <span class="truncate">${esc(item.label)}</span>${badge}</a>`;
  }).join("");
}

function setText(id: string, text: string): void {
  const el = $(id);
  if (el.textContent !== text) el.textContent = text;
}

// Local-only actions show on the local host and are left out elsewhere, rather
// than sitting greyed out on overview and server pages.
function setLocalActionState(local: boolean): void {
  $("newBtn").classList.toggle("hidden", !local);
  const active = activeInstanceName();
  const target = active || store.data.instances[0]?.name || "";
  const term = $("termBtn");
  term.classList.toggle("hidden", !local || !target);
  if (target) {
    setText("termLabel", `Terminal · ${target}`);
    const title = active ? `Open a shell in ${target}` : `Open a shell in ${target}, the first dev instance`;
    if (term.title !== title) term.title = title;
  }
  // "Start all" / "Stop all" act on Sandbox dev instances only, never on hosted
  // apps; with no dev instances there is nothing for them to do.
  const bulk = local && showBulkActions(store.data.instances.length);
  for (const id of ["startAll", "stopAll"]) $(id).classList.toggle("hidden", !bulk);
}

export function renderSidebar(forceHost = false): void {
  // Don't rewrite the list out from under an open row menu (the 5s poll would
  // otherwise close it mid-interaction). Action clicks call rowMenuClose()
  // before re-rendering, so this only ever skips a passive poll tick.
  if (document.querySelector("[data-rowmenu-pop]:not(.hidden)")) return;
  // Keep an open keyboard/mouse host menu stable during passive polling. Full
  // route renders pass forceHost so back/forward navigation stays accurate.
  if (!forceHost && document.querySelector("#hostSelector[open]")) return;
  const active = currentRoute();
  const context = hostContext(active);
  const activeHost = context.kind === "remote" ? context.name : context.kind;
  // Patch in place and skip DOM writes when the markup is unchanged.
  patchHtml($("hostSelectorSlot"), sidebarHostSelector(activeHost));
  if (forceHost) document.getElementById("hostSelector")?.removeAttribute("open");
  patchHtml($("primaryNav"), primaryNav(active));
  const localItems = store.data.instances;
  let total = 0, running = 0, markup = "";
  if (context.kind === "local") {
    total = localItems.length;
    running = localItems.filter(item => item.running).length;
    markup = localItems.length ? localItems.map(listItem).join("")
      : `<div class="px-3 py-3 text-[11px] text-neutral-400">No local instances yet</div>`;
  } else if (context.kind === "remote") {
    const inventory = store.remote[context.name];
    const rows = inventory?.instances?.rows || [];
    total = rows.length;
    running = rows.filter(row => row.running).length;
    markup = remoteItems(context.name);
  } else {
    total = localItems.length;
    running = localItems.filter(item => item.running).length;
    markup = groupLabel(localHostName()) + (localItems.length ? localItems.map(listItem).join("") : `<div class="px-3 py-2 text-[11px] text-neutral-400">No local instances</div>`);
    for (const remote of store.data.remotes) {
      if (remote.local) continue; // the same machine as the local group above
      const rows = store.remote[remote.name]?.instances?.rows || [];
      total += rows.length;
      running += rows.filter(row => row.running).length;
      markup += groupLabel(remote.name + " · remote") + remoteItems(remote.name);
    }
  }
  patchHtml($("list"), markup);
  if (context.kind === "remote" && !store.remote[context.name]) {
    setText("runcount", store.remoteBusy[context.name] ? "…" : "—");
    setText("footstat", store.remoteBusy[context.name]
      ? "loading remote inventory" : "remote inventory not loaded");
  } else {
    setText("runcount", running + "/" + total);
    setText("footstat", total ? running + " of " + total + " running"
      : context.kind === "all" ? "no known instances" : "no instances reported");
  }
  setLocalActionState(context.kind === "local");
}

// Detail re-render guard: don't clobber an open input/modal or unchanged DOM.
let detailSig = "";
function detailSignature(route: Route): string {
  if (route.page === "instance") {
    const r = store.data.instances.find((i) => i.name === route.name) || null;
    if (!r) return "instance:none:" + route.name + ":" + store.localLoaded;
    return JSON.stringify(["instance", r.name, r.running, r.server, r.focus,
      r.project, !!r.pending, r.url, r.domain || "",
      store.busy[r.name] || "", store.data.plugins.length, !!store.usage]);
  }
  if (route.page === "usage") return "usage:" + store.usageLoading + ":" + JSON.stringify(store.usage);
  if (route.page === "settings") return "settings:" + JSON.stringify(store.data.remotes) + store.localLoaded + store.sync.error;
  if (route.page === "stack") return `stack:${route.remote}/${route.slug}:` + store.hostingError + ":" + JSON.stringify(store.hosting);
  if (route.page === "hosting") return "hosting:" + store.hostingError + ":" + JSON.stringify(store.hosting);
  if (route.page === "local-host") {
    const server = thisServer();
    // The server row arrives after the first render; its presence alone must
    // re-render the page, or it keeps saying "This machine" until the next change.
    return "local-host:" + JSON.stringify(store.data.instances) + ":" + (server ? server.name : "-") + ":" +
      !!(server && store.remoteBusy[server.name]) + ":" + JSON.stringify(server ? store.remote[server.name] || null : null);
  }
  if (route.page === "remote" || route.page === "storage" || route.page === "remote-instance") return route.page + ":" + route.name + ":" + (route.page === "remote-instance" ? route.instance : "") + ":" + !!store.remoteBusy[route.name] + ":" + JSON.stringify(store.remote[route.name] || null);
  // A background poll's start and end are not page changes: only its result is.
  if (route.page === "home") return "home:" + store.sync.lastCompleted + ":" + JSON.stringify(store.data) + ":" + JSON.stringify(store.remote) + ":" + JSON.stringify(store.remoteBusy);
  if (route.page === "notfound") return "notfound:" + location.pathname;
  return route.page;
}

// A redraw waits while someone is typing, choosing or reading a confirmation.
// Open <details>, scroll position and focus survive redraws on their own,
// because a redraw of the same page patches nodes in place (ui/morph.ts).
function userIsInteracting(): boolean {
  const a = document.activeElement as HTMLElement | null;
  if (a && (a.tagName === "INPUT" || a.tagName === "SELECT" || a.tagName === "TEXTAREA" || a.isContentEditable)) return true;
  if (!$("modal").classList.contains("hidden")) return true;
  if ($("detail").querySelector("[data-csel-pop]:not(.hidden), [data-rowmenu-pop]:not(.hidden)")) return true;
  return false;
}

function loadingView(text: string): string {
  return `<div role="status" class="px-6 py-16 text-center text-[13px] ${theme.quiet}">${esc(text)}</div>`;
}

function viewForRoute(route: Route): string {
  switch (route.page) {
    case "create": return createView();
    case "usage": return usageView();
    case "settings": return settingsView();
    case "runs": return runsView();
    case "hosting": return hostingView();
    case "stack": return stackView(route.remote, route.slug);
    case "local-host": return localHostView();
    case "storage": return storageView(route.name, store.remote[route.name]);
    case "remote": return remoteView(route.name, store.remote[route.name]);
    case "remote-instance": return remoteView(route.name, store.remote[route.name], route.instance);
    case "instance": {
      const r = store.data.instances.find((i) => i.name === route.name) || null;
      if (r) return instanceView(r);
      if (!store.localLoaded) return loadingView("Loading dev instances…");
      return notFoundView("Instance not found",
        `No dev instance named “${route.name}” is on this machine. It may have been deleted.`,
        localHostPath(), "Show dev instances");
    }
    case "home": return hostsView();
    default: return notFoundView("Page not found", "This address does not match any page in the panel.");
  }
}

let detailPath: string | null = null;
let enterTimer = 0;

// The fade plays once per route change and never on a poll redraw.
function playRouteEnter(detail: HTMLElement): void {
  detail.classList.remove("route-enter");
  void detail.offsetWidth;
  detail.classList.add("route-enter");
  window.clearTimeout(enterTimer);
  enterTimer = window.setTimeout(() => detail.classList.remove("route-enter"), 260);
}

export function renderDetail(force: boolean): void {
  const route = currentRoute();
  const sig = detailSignature(route) + store.sync.error + JSON.stringify(store.operations);
  if (!force && sig === detailSig) return;
  if (!force && userIsInteracting()) return;
  detailSig = sig;
  captureCreateDraft();
  const focused = document.activeElement as HTMLInputElement | null;
  const focusId = focused?.id;
  const selection = focusId === "createProject" || focusId === "createLabel"
    ? [focused?.selectionStart ?? null, focused?.selectionEnd ?? null] : null;
  const inventoryWarning = store.sync.error && ["instance", "local-host", "create"].includes(route.page)
    ? '<p role="status" class="m-4 text-[12px] text-amber-600">Local inventory could not be refreshed. Existing rows may be stale; an empty list does not confirm there are no instances.</p>' : "";
  const html = activityView() + inventoryWarning + viewForRoute(route);
  // Read the path after the view: a stack page may canonicalize its URL.
  const path = location.pathname;
  const replace = detailWriteMode(detailPath, path) === "replace";
  detailPath = path;
  const detail = $("detail");
  const changed = patchHtml(detail, html, replace);
  if (replace) {
    if (!location.hash) detail.scrollTop = 0;
    playRouteEnter(detail);
  }
  if (route.page === "create" && changed) {
    initCreateView();
    if (selection && focusId) {
      const replacement = document.getElementById(focusId) as HTMLInputElement | null;
      if (replacement && document.activeElement !== replacement) {
        replacement.focus();
        replacement.setSelectionRange(selection[0] ?? null, selection[1] ?? null);
      }
    }
  }
}

// Full render (on navigation / explicit action).
export function render(): void { renderSidebar(true); renderDetail(true); }
