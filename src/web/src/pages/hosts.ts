import { esc } from "../dom";
import { localHostName, localHostStatus, otherRemotes, remoteLabel, store, thisServer } from "../state";
import { hostedTargetsSection } from "./hosting";
import { hostingPath, hostingTargetPath, instancePath, localHostPath, remotePath } from "../router";
import { theme } from "../theme";
import { hostedCountText, snapshotLabel } from "../ui/hostlabels";
import type { RemoteInventory } from "../types";

type HostKind = "all" | "local" | "remote";

function hostIcon(kind: HostKind, ready = true): string {
  const dot = kind === "all" ? "bg-blue-500" : ready ? "bg-emerald-500" : "bg-amber-400";
  const color = kind === "all" ? "text-blue-600 dark:text-blue-400"
    : kind === "local" ? "text-emerald-600 dark:text-emerald-400"
    : "text-blue-700 dark:text-blue-300";
  const shape = kind === "all"
    ? `<path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z"/>`
    : kind === "local"
      ? `<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8M12 17v4"/>`
      : `<rect x="4" y="3" width="16" height="8" rx="2"/><rect x="4" y="13" width="16" height="8" rx="2"/><path d="M8 7h.01M8 17h.01"/>`;
  return `<span class="host-icon relative flex shrink-0 items-center justify-center rounded-lg bg-white dark:bg-neutral-800 ${color}">
    <svg aria-hidden="true" class="h-4 w-4" viewBox="0 0 24 24" fill="${kind === "all" ? "currentColor" : "none"}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${shape}</svg>
    <span aria-hidden="true" class="host-dot absolute rounded-full border-neutral-100 dark:border-neutral-950 ${dot}"></span>
  </span>`;
}

export function sidebarHostSelector(active = "all"): string {
  const activeRemote = store.data.remotes.find(remote => remote.name === active);
  // The server's resource view is the same machine as the local host: one entry.
  const sameMachine = !!activeRemote?.local;
  const currentKind: HostKind = active === "local" || sameMachine ? "local" : activeRemote ? "remote" : "all";
  const currentName = currentKind === "local" ? localHostName()
    : activeRemote ? remoteLabel(activeRemote.name) : "All hosts";
  const currentReady = currentKind !== "remote" || !!activeRemote?.control_ready;
  const currentStatus = currentKind === "all" ? "Host overview"
    : sameMachine ? "Memory, disk and containers"
    : currentKind === "local" ? localHostStatus()
    : currentReady ? "Remote available" : "Remote unavailable";
  const optionClass = "flex w-full items-center gap-2.5 rounded-md px-2 py-2 text-left text-[13px] hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-blue-500 dark:hover:bg-neutral-800";
  const option = (href: string, name: string, kind: HostKind, ready: boolean, status: string, selected: boolean): string =>
    `<a href="${href}" data-link ${selected ? 'aria-current="page"' : ""} class="${optionClass} ${selected ? "bg-blue-50 text-blue-800 dark:bg-blue-950 dark:text-blue-100" : "text-neutral-700 dark:text-neutral-200"}">
      ${hostIcon(kind, ready)}<span class="min-w-0 flex-1"><span class="block truncate font-medium">${esc(name)}</span><span class="block truncate text-[10px] text-neutral-400">${esc(status)}</span></span>
    </a>`;
  const remotes = otherRemotes().map(remote => option(
    remotePath(remote.name), remoteLabel(remote.name), "remote", remote.control_ready,
    remote.control_ready ? "Remote available" : "Remote unavailable", active === remote.name,
  )).join("");
  return `<details class="group relative" id="hostSelector">
    <summary aria-label="Choose host. Current host: ${esc(currentName)}" class="flex cursor-pointer items-center gap-2.5 rounded-lg px-2 py-2 text-left hover:bg-neutral-200/60 focus:outline-none focus:ring-2 focus:ring-blue-500 dark:hover:bg-neutral-900">
      ${hostIcon(currentKind, currentReady)}
      <span class="min-w-0 flex-1"><span class="block truncate text-[13px] font-semibold text-neutral-900 dark:text-neutral-50">${esc(currentName)}</span><span class="block truncate text-[10px] text-neutral-400">${esc(currentStatus)}</span></span>
      <svg aria-hidden="true" class="h-4 w-4 shrink-0 text-neutral-400" viewBox="0 0 24 24" fill="none"><path d="m7 10 5 5 5-5" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
    </summary>
    <nav aria-label="Hosts" class="absolute left-0 right-0 z-50 mt-1 max-h-64 space-y-0.5 overflow-auto rounded-lg border border-neutral-200 bg-white p-2 shadow-xl dark:border-neutral-700 dark:bg-neutral-900">
      ${option("/", "All hosts", "all", true, "Host overview", active === "all")}
      ${option(localHostPath(), localHostName(), "local", true, localHostStatus(), currentKind === "local")}${remotes}
    </nav>
  </details>`;
}

function hostCard(name: string, href: string, kind: string, ready: boolean,
                  total: string, running: string, memory: string, note: string): string {
  return `<a href="${href}" data-link class="${theme.panel} group block p-5 hover:border-blue-300 dark:hover:border-blue-700 focus:outline-none focus:ring-2 focus:ring-blue-500">
    <div class="flex items-start gap-3">
      <span class="mt-1 h-2.5 w-2.5 shrink-0 rounded-full ${ready ? "bg-emerald-500" : "bg-amber-400"}"></span>
      <div class="min-w-0 flex-1"><div class="${theme.label}">${esc(kind)}</div>
        <h2 class="mt-1 truncate text-[16px] font-semibold text-neutral-900 dark:text-white">${esc(name)}</h2></div>
      <span aria-hidden="true" class="text-neutral-400 group-hover:text-blue-600">→</span>
    </div>
    <div class="mt-5 grid grid-cols-3 gap-3 border-t border-neutral-200 pt-4 dark:border-neutral-800">
      <div><div class="${theme.label}">Instances</div><div class="mt-1 text-[18px] font-semibold tabular-nums">${esc(total)}</div></div>
      <div><div class="${theme.label}">Running</div><div class="mt-1 text-[18px] font-semibold tabular-nums">${esc(running)}</div></div>
      <div><div class="${theme.label}">RAM</div><div class="mt-1 text-[14px] font-semibold tabular-nums">${esc(memory)}</div></div>
    </div>
    <p class="mt-4 text-[12px] ${theme.quiet}">${esc(note)}</p>
  </a>`;
}

// Kept as a compatibility shim for the remote page while host navigation lives
// in the persistent sidebar. Returning no markup prevents duplicate selectors.
export function hostRail(_active = "all"): string { return ""; }

const percent = (used?: number | null, total?: number | null): string =>
  used == null || !total ? "—" : `${Math.round(used * 100 / total)}%`;

function cardStat(label: string, value: string): string {
  return `<div><div class="${theme.label}">${esc(label)}</div><div class="mt-1 text-[18px] font-semibold tabular-nums">${esc(value)}</div></div>`;
}

// One card for the machine serving this panel: its dev instances, hosted apps
// and live resources together, with a link to each view.
function thisServerCard(name: string, data: RemoteInventory | undefined, busy: boolean, ready: boolean): string {
  const dev = store.data.instances;
  const devRunning = dev.filter(instance => instance.running).length;
  const hosted = data?.hosted_targets;
  const pending = busy ? "…" : "—";
  const ram = data?.host?.memory_used_percent == null ? pending : `${data.host.memory_used_percent}%`;
  const disk = data?.host ? percent(data.host.disk_used_bytes, data.host.disk_total_bytes) : pending;
  const note = busy && !data ? "Reading this server…" : data ? snapshotLabel(data.evidence_status, data.scan_mode)
    : ready ? "Waiting for the first snapshot" : "Resource view unavailable";
  const link = (href: string, text: string): string =>
    `<a href="${href}" data-link class="text-[12px] font-medium text-blue-700 hover:underline dark:text-blue-300">${esc(text)}</a>`;
  return `<section class="${theme.panel} p-5" aria-labelledby="this-server-card">
    <div class="flex items-start gap-3">
      <span class="mt-1 h-2.5 w-2.5 shrink-0 rounded-full ${ready ? "bg-emerald-500" : "bg-amber-400"}"></span>
      <div class="min-w-0 flex-1"><div class="${theme.label}">Sandbox server</div>
        <h2 id="this-server-card" class="mt-1 truncate text-[16px] font-semibold text-neutral-900 dark:text-white"><a href="${localHostPath()}" data-link class="hover:underline">This server</a></h2></div>
    </div>
    <div class="mt-5 grid grid-cols-2 gap-3 border-t border-neutral-200 pt-4 dark:border-neutral-800 sm:grid-cols-4">
      ${cardStat("Hosted apps", hosted ? String(hosted.total) : pending)}
      ${cardStat("Dev instances", `${devRunning}/${dev.length}`)}
      ${cardStat("RAM", ram)}
      ${cardStat("Disk", disk)}
    </div>
    <div class="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2">
      ${link(hostingPath(), "Stacks & sites")}${link(remotePath(name), "Resources")}${link(localHostPath(), "Dev instances")}
      <span class="ml-auto text-[11px] ${theme.quiet}">${esc(note)}</span>
    </div>
  </section>`;
}

// Hosted apps lead the overview on a server that runs them.
function liveHostedSection(name: string, data: RemoteInventory | undefined): string {
  const hosted = data?.hosted_targets;
  if (!hosted?.total) return "";
  const rows = [...hosted.rows].sort((a, b) => Number(!!b.running) - Number(!!a.running) || a.key.localeCompare(b.key));
  const shown = rows.slice(0, 8);
  const items = shown.map(row => {
    const state = row.running ? ["running", "bg-emerald-500"] : row.running === null ? ["checking…", "bg-neutral-300 dark:bg-neutral-600"] : ["stopped", "bg-neutral-300 dark:bg-neutral-600"];
    return `<a href="${esc(hostingTargetPath(name, row.project, row.environment))}" data-link class="flex items-center gap-3 border-t border-neutral-200 px-4 py-3 first:border-t-0 hover:bg-neutral-50 focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500 dark:border-neutral-800 dark:hover:bg-neutral-800/50">
      <span class="h-2 w-2 shrink-0 rounded-full ${state[1]}"></span>
      <span class="min-w-0 flex-1"><span class="block truncate text-[13px] font-medium text-neutral-900 dark:text-white">${esc(row.project)} <span class="font-normal ${theme.quiet}">· ${esc(row.environment)}</span></span>${row.stack_slug ? `<span class="block truncate text-[11px] ${theme.quiet}">stack ${esc(row.stack_slug)}</span>` : ""}</span>
      <span class="text-[11px] ${theme.quiet}">${state[0]}</span><span aria-hidden="true" class="text-neutral-400">→</span></a>`;
  }).join("");
  const more = rows.length > shown.length ? `<div class="border-t border-neutral-200 px-4 py-2.5 text-[12px] dark:border-neutral-800"><a href="${hostingPath()}" data-link class="text-blue-700 hover:underline dark:text-blue-300">${rows.length - shown.length} more on Stacks &amp; sites</a></div>` : "";
  return `<section><div class="mb-3 flex flex-wrap items-center justify-between gap-2"><h2 class="text-[14px] font-semibold">Live on this server</h2><a href="${hostingPath()}" data-link class="${theme.button}">Open Stacks &amp; sites</a></div>
    <div class="${theme.panel} overflow-hidden">${items}${more}</div></section>`;
}

export function hostsView(): string {
  const localTotal = store.data.instances.length;
  const localRunning = store.data.instances.filter(instance => instance.running).length;
  const server = thisServer();
  const serverData = server ? store.remote[server.name] : undefined;
  const remoteCards = otherRemotes().map(remote => {
    const data = store.remote[remote.name];
    const busy = store.remoteBusy[remote.name];
    const total = data?.instances ? String(data.instances.total) : busy ? "…" : "—";
    const running = data?.instances ? String(data.instances.running) : busy ? "…" : "—";
    const memory = data?.host?.memory_used_percent == null ? "—" : `${data.host.memory_used_percent}%`;
    const hosted = data?.hosted_targets ? `${data.hosted_targets.total} hosted app${data.hosted_targets.total === 1 ? "" : "s"} · ` : "";
    const note = busy && !data ? "Reading host…" : data
      ? `${hosted}${snapshotLabel(data.evidence_status, data.scan_mode)}`
      : remote.control_ready ? "Waiting for the first snapshot" : "Host not reachable";
    return hostCard(remoteLabel(remote.name), remotePath(remote.name), "Remote host", remote.control_ready,
      total, running, memory, note);
  }).join("");
  const localCard = server
    ? thisServerCard(server.name, serverData, !!store.remoteBusy[server.name], server.control_ready)
    : hostCard(localHostName(), localHostPath(), localHostStatus(), true, String(localTotal), String(localRunning), "—", "Open local instances and lifecycle controls");
  const remoteInstances = otherRemotes().reduce((sum, remote) =>
    sum + (store.remote[remote.name]?.instances?.total || 0), 0);
  const knownHosts = 1 + otherRemotes().length;
  const status = store.sync.lastCompleted
    ? `Updated ${new Date(store.sync.lastCompleted).toLocaleTimeString()}` : "Loading inventories…";
  const stats: Array<[string, number | string]> = [["Hosts", knownHosts], ["Known instances", localTotal + remoteInstances], ["Local running", localRunning]];
  stats.push(server ? ["Hosted apps", serverData?.hosted_targets ? serverData.hosted_targets.total : "—"] : ["Remote hosts", otherRemotes().length]);
  const refreshButton = otherRemotes().length || server ? `<button class="${theme.button}" onclick="sb.refreshHosts()">Refresh hosts</button>` : "";

  return `<div class="${theme.page}"><div class="${theme.shell} space-y-6">
    <header class="space-y-4"><div class="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
      <div><div class="${theme.label}">Overview</div><h1 class="mt-1 text-[26px] font-semibold tracking-tight">All Sandbox hosts</h1>
      <p class="mt-1 text-[13px] ${theme.muted}">${server ? "Hosted apps, dev instances and capacity on this server and any remote hosts." : "One view of local and remote WordPress capacity."}</p></div>
      <div class="flex flex-wrap items-center justify-end gap-3"><div role="status" class="text-[12px] ${store.sync.error ? "text-red-700 dark:text-red-300" : theme.quiet}">${esc(store.sync.error || status)}</div>${refreshButton}</div>
    </div></header>
    ${server ? liveHostedSection(server.name, serverData) : ""}
    <section class="${theme.panel} grid grid-cols-2 gap-px overflow-hidden bg-neutral-200 p-0 dark:bg-neutral-800 sm:grid-cols-4">
      ${stats.map(([label, value]) => `<div class="bg-white p-4 dark:bg-neutral-900"><div class="${theme.label}">${esc(label)}</div><div class="mt-1 text-[24px] font-semibold tabular-nums">${esc(String(value))}</div></div>`).join("")}
    </section>
    <section><div class="mb-3 flex items-center justify-between"><h2 class="text-[14px] font-semibold">Hosts</h2><span class="text-[11px] ${theme.quiet}">Select a host to inspect it</span></div>
      <div class="grid gap-4 lg:grid-cols-2">${localCard}${remoteCards}</div>
    </section>
  </div></div>`;
}

export function localHostView(): string {
  const instances = store.data.instances;
  const running = instances.filter(instance => instance.running).length;
  const pending = instances.filter(instance => instance.pending).length;
  const stopped = Math.max(0, instances.length - running - pending);
  // On a Sandbox server this page is the server itself: its `sb host apply`
  // targets come from the server's own inventory, counted apart from dev
  // instances. When it hosts apps, they lead; nothing here acts on them.
  const server = thisServer();
  const inventory = server ? store.remote[server.name] : undefined;
  const hosted = inventory?.hosted_targets;
  const hostsApps = !!hosted && hosted.total > 0;
  const devEmpty = instances.length === 0;
  const stats: Array<[string, string | number]> = [];
  if (server) stats.push(["Hosted apps", hosted ? hosted.total : inventory ? "unknown" : "…"],
    ["Hosted running", hosted ? (hosted.running ?? "checking…") : inventory ? "unknown" : "…"]);
  stats.push(["Dev instances", instances.length], ["Dev running", running]);
  if (!server || !devEmpty) stats.push(["Stopped", stopped], ["Pending", pending]);
  const rows = instances.length ? instances.map(instance => `<a href="${instancePath(instance.name)}" data-link class="flex items-center gap-3 border-t border-neutral-200 px-4 py-3 first:border-t-0 hover:bg-neutral-50 focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500 dark:border-neutral-800 dark:hover:bg-neutral-800/50">
    <span class="h-2 w-2 shrink-0 rounded-full ${instance.running ? "bg-emerald-500" : instance.pending ? "bg-amber-400" : "bg-neutral-300 dark:bg-neutral-600"}"></span>
    <span class="min-w-0 flex-1"><span class="block truncate text-[13px] font-medium text-neutral-900 dark:text-white">${esc(instance.name)}</span><span class="block truncate text-[11px] ${theme.quiet}">${esc(instance.project || "Local project")} · ${esc(instance.server || "server unknown")}</span></span>
    <span class="text-[11px] ${theme.quiet}">${instance.pending ? "pending" : instance.running ? "running" : "stopped"}</span><span aria-hidden="true" class="text-neutral-400">→</span>
  </a>`).join("")
    : server
      ? `<div class="p-6 text-center text-[13px] ${theme.quiet}">No Sandbox dev instances on this server.${hostsApps ? " Its hosted apps are listed above." : ""}</div>`
      : `<div class="p-6 text-center text-[13px] ${theme.quiet}">No local instances yet. Use New instance to create one from a local project.</div>`;
  // The create prompt belongs to a dev machine; on a server with no dev
  // instances it would only suggest the server is empty.
  const newButton = server && devEmpty ? "" : `<a href="/create" data-link class="${theme.primary}">New instance</a>`;
  const devSection = `<section><div class="mb-3 flex items-center justify-between gap-3"><h2 class="text-[14px] font-semibold">Sandbox dev instances</h2>${newButton}</div><div class="${theme.panel} overflow-hidden">${rows}</div></section>`;
  const hostedSection = server ? hostedTargetsSection(server.name, hosted, !inventory) : "";
  const title = server ? "This server" : "This machine";
  const subtitle = server
    ? hostsApps ? `${hostedCountText(hosted!.total, hosted!.running)}; ${devEmpty ? "no Sandbox dev instances" : `${instances.length} Sandbox dev instance${instances.length === 1 ? "" : "s"}`}. Hosted apps are read-only here.`
      : "Sandbox dev instances and any hosted apps on this server."
    : "Local Sandbox instances and lifecycle controls.";
  const lead = hostsApps ? `<div class="flex items-center justify-between gap-3"><span class="text-[12px] ${theme.muted}">Every hosted app links to its row on <a data-link href="${hostingPath()}" class="text-blue-700 hover:underline dark:text-blue-300">Stacks and hosted sites</a>.</span></div>` : "";
  const links = server ? `<div class="mt-3 flex flex-wrap gap-2"><a href="${hostingPath()}" data-link class="${theme.button}">Stacks &amp; sites</a><a href="${remotePath(server.name)}" data-link class="${theme.button}">Resources</a></div>` : "";

  return `<div class="${theme.page}"><div class="${theme.shell} space-y-6">
    <header><div class="${theme.label}">${server ? "Sandbox server" : "Local host"}</div><h1 class="mt-1 text-[26px] font-semibold tracking-tight">${title}</h1><p class="mt-1 text-[13px] ${theme.muted}">${esc(subtitle)}</p>${links}</header>
    <section class="${theme.panel} grid grid-cols-2 gap-px overflow-hidden bg-neutral-200 p-0 dark:bg-neutral-800 ${stats.length > 4 ? "sm:grid-cols-3 lg:grid-cols-6" : "sm:grid-cols-4"}">
      ${stats.map(([label, value]) => `<div class="bg-white p-4 dark:bg-neutral-900"><div class="${theme.label}">${esc(label)}</div><div class="mt-1 text-[24px] font-semibold tabular-nums">${esc(String(value))}</div></div>`).join("")}
    </section>
    ${hostsApps ? `${lead}${hostedSection}${devSection}` : `${devSection}${hostedSection}`}
  </div></div>`;
}
