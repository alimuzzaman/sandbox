import { esc } from "../dom";
import { localHostName, localHostStatus, otherRemotes, remoteLabel, store, thisServer } from "../state";
import { hostedTargetsSection } from "./hosting";
import { hostMetricValues, hostResourcePanel } from "./remote";
import { hostingPath, hostingTargetPath, instancePath, localHostPath, remotePath } from "../router";
import { theme } from "../theme";
import { snapshotLabel } from "../ui/hostlabels";
import type { RemoteInventory } from "../types";

type HostKind = "all" | "local" | "remote";
type Tone = "good" | "warn" | "quiet";
type Fact = [label: string, value: string | number];

function hostIcon(kind: HostKind): string {
  const shape = kind === "all"
    ? `<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>`
    : kind === "local"
      ? `<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8M12 17v4"/>`
      : `<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M3 12h18M7 8h.01M7 16h.01M12 8h5M12 16h5"/>`;
  return `<span class="ops-host-icon"><svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${shape}</svg></span>`;
}

export function sidebarHostSelector(active = "all"): string {
  const activeRemote = store.data.remotes.find(remote => remote.name === active);
  const sameMachine = !!activeRemote?.local;
  const currentKind: HostKind = active === "local" || sameMachine ? "local" : activeRemote ? "remote" : "all";
  const currentName = currentKind === "local" ? localHostName() : activeRemote ? remoteLabel(activeRemote.name) : "All hosts";
  const currentStatus = currentKind === "all" ? "Host overview"
    : sameMachine ? "Host resources"
    : currentKind === "local" ? localHostStatus()
    : activeRemote?.control_ready ? "Remote available" : "Remote unavailable";
  const option = (href: string, name: string, kind: HostKind, status: string, selected: boolean): string =>
    `<a href="${href}" data-link ${selected ? 'aria-current="page"' : ""} class="ops-host-option">
      ${hostIcon(kind)}<span class="ops-host-option-label"><strong>${esc(name)}</strong><small>${esc(status)}</small></span>
    </a>`;
  const remotes = otherRemotes().map(remote => option(
    remotePath(remote.name), remoteLabel(remote.name), "remote",
    remote.control_ready ? "Remote available" : "Remote unavailable", active === remote.name,
  )).join("");
  return `<details id="hostSelector" class="ops-host-selector">
    <summary aria-label="Choose host. Current host: ${esc(currentName)}">
      ${hostIcon(currentKind)}<span class="ops-host-option-label"><strong>${esc(currentName)}</strong><small>${esc(currentStatus)}</small></span>
      <span class="ops-chevron" aria-hidden="true"></span>
    </summary>
    <nav aria-label="Hosts">
      ${option("/", "All hosts", "all", "Host overview", currentKind === "all")}
      ${option(localHostPath(), localHostName(), "local", localHostStatus(), currentKind === "local")}${remotes}
    </nav>
  </details>`;
}

let hostSelectorInitialized = false;

export function initHostsUI(): void {
  if (hostSelectorInitialized) return;
  hostSelectorInitialized = true;
  document.addEventListener("click", event => {
    const selector = document.querySelector<HTMLDetailsElement>("#hostSelector[open]");
    if (selector && event.target instanceof Node && !selector.contains(event.target)) selector.open = false;
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    const selector = document.querySelector<HTMLDetailsElement>("#hostSelector[open]");
    if (!selector || !selector.contains(document.activeElement)) return;
    event.preventDefault();
    // Let the surrounding navigation drawer handle a subsequent Escape.
    event.stopPropagation();
    selector.open = false;
    selector.querySelector("summary")?.focus();
  }, true);
}

function badge(label: string, tone: Tone): string {
  return `<span class="ops-badge" data-tone="${tone}">${esc(label)}</span>`;
}

function facts(values: Fact[]): string {
  return `<dl class="ops-stats">${values.map(([label, value]) => `<div class="ops-stat">
    <dt class="ops-stat-label">${esc(label)}</dt><dd class="ops-stat-value">${esc(value)}</dd></div>`).join("")}</dl>`;
}

function hostCard(
  name: string, href: string, kind: Exclude<HostKind, "all">, state: [label: string, tone: Tone],
  values: Fact[], note: string, actions: Array<[href: string, label: string]> = [],
): string {
  return `<article class="ops-panel ops-host-card">
    <div class="ops-host-card-header">
      ${hostIcon(kind)}<h3><a class="ops-link" data-link href="${href}">${esc(name)}</a></h3>${badge(...state)}
    </div>
    ${facts(values)}
    <div class="ops-host-card-footer"><span class="ops-muted">${esc(note)}</span>
      <div class="ops-actions">${actions.map(([path, label]) => `<a class="ops-link" data-link href="${path}">${esc(label)}</a>`).join("")}</div>
    </div>
  </article>`;
}

function inventoryNote(data: RemoteInventory | undefined, busy: boolean, available: boolean): string {
  if (busy) return "Reading host inventory…";
  if (data) return snapshotLabel(data.evidence_status, data.scan_mode);
  return available ? "Waiting for a snapshot" : "Host inventory unavailable";
}

function hostFacts(data?: RemoteInventory): Fact[] {
  const { memory, disk } = hostMetricValues(data);
  return [
    ["Memory", memory === null ? "Unknown" : `${Number(memory.toFixed(1))}%`],
    ["Disk", disk === null ? "Unknown" : `${Number(disk.toFixed(1))}%`],
  ];
}

function liveHostedSection(name: string, data: RemoteInventory | undefined): string {
  const hosted = data?.hosted_targets;
  if (!hosted?.total) return "";
  const rows = [...hosted.rows].sort((a, b) => Number(!!b.running) - Number(!!a.running) || a.key.localeCompare(b.key));
  const visible = rows.slice(0, 8);
  const items = visible.map(row => {
    const state = row.running ? badge("Running", "good") : row.running === null ? badge("Checking", "quiet") : badge("Stopped", "quiet");
    const href = esc(hostingTargetPath(name, row.project, row.environment));
    return `<tr>
      <th scope="row"><a class="ops-link" href="${href}" data-link>${esc(row.project)}</a></th>
      <td>${esc(row.environment)}</td><td>${state}</td><td>${esc(row.stack_slug || "—")}</td>
    </tr>`;
  }).join("");
  const more = rows.length - visible.length;
  return `<section class="ops-live-stacks"><div class="ops-section-heading"><div><h2>Stacks &amp; sites</h2>
    <p>${esc(hosted.total)} hosted on ${esc(remoteLabel(name))}</p></div>
    <a href="${hostingPath()}" data-link class="ops-button">Open Stacks &amp; sites</a></div>
    <div class="ops-panel"><div class="ops-table-scroll" tabindex="0" role="region" aria-label="Stacks and sites"><table class="ops-table">
      <thead><tr><th scope="col">Project</th><th scope="col">Environment</th><th scope="col">State</th><th scope="col">Stack</th></tr></thead>
      <tbody>${items || '<tr><td colspan="4" class="ops-muted">No detail rows reported.</td></tr>'}</tbody></table></div>
      ${more > 0 ? `<a href="${hostingPath()}" data-link class="ops-link ops-more-link">View ${more} more</a>` : ""}
    </div></section>`;
}

export function hostsView(): string {
  const instances = store.data.instances;
  const localTotal = store.localLoaded ? instances.length : "Unknown";
  const localRunning = store.localLoaded ? instances.filter(instance => instance.running).length : "Unknown";
  const server = thisServer();
  const serverData = server ? store.remote[server.name] : undefined;
  const remotes = otherRemotes();
  // Prefer the panel server, then a registered remote with an inventory already
  // loaded. This overview never starts extra per-host requests.
  const resourceHost = server || remotes.find(remote => store.remote[remote.name]?.host) || remotes.find(remote => remote.control_ready);
  const resourceName = resourceHost?.name;
  const resourceData = resourceName ? store.remote[resourceName] : undefined;
  const remoteCard = remotes.map(remote => {
    const data = store.remote[remote.name];
    return hostCard(remoteLabel(remote.name), remotePath(remote.name), "remote",
      remote.control_ready ? ["Control available", "good"] : ["Control unavailable", "warn"],
      [["Dev instances", data?.instances?.total ?? "Unknown"], ["Running", data?.instances?.running ?? "Unknown"], ...hostFacts(data)],
      inventoryNote(data, !!store.remoteBusy[remote.name], remote.control_ready),
      [[remotePath(remote.name), "Resources"]]);
  }).join("");
  const localCard = server ? hostCard("This server", localHostPath(), "local", ["Panel host", "good"],
    [["Hosted apps", serverData?.hosted_targets?.total ?? "Unknown"], ["Dev instances", localTotal], ...hostFacts(serverData)],
    inventoryNote(serverData, !!store.remoteBusy[server.name], server.control_ready),
    [[hostingPath(), "Stacks & sites"], [remotePath(server.name), "Resources"], [localHostPath(), "Dev instances"]])
    : hostCard(localHostName(), localHostPath(), "local", ["This machine", "quiet"],
      [["Dev instances", localTotal], ["Running", localRunning]],
      "Local instance lifecycle controls", [[localHostPath(), "Dev instances"]]);
  const knownInstances = remotes.reduce((sum, remote) => sum + (store.remote[remote.name]?.instances?.total ?? 0), instances.length);
  const knowsInstanceCount = store.localLoaded || remotes.some(remote => !!store.remote[remote.name]?.instances);
  const stats: Fact[] = [
    ["Hosts", 1 + remotes.length],
    ["Known dev instances", knowsInstanceCount ? knownInstances : "Unknown"],
    ["Local running", localRunning],
    server ? ["Hosted on this server", serverData?.hosted_targets?.total ?? "Unknown"] : ["Remote hosts", remotes.length],
  ];
  const status = store.sync.error || (store.sync.lastCompleted
    ? `Inventory updated ${new Date(store.sync.lastCompleted).toLocaleTimeString()}`
    : "Waiting for inventory");
  const refresh = remotes.length || server
    ? `<button type="button" class="ops-button"${Object.values(store.remoteBusy).some(Boolean) ? " disabled" : ""} data-page-action="refresh-hosts">Refresh hosts</button>`
    : "";

  return `<div class="${theme.page} ops-page"><div class="${theme.shell} ops-shell ops-overview">
    <header class="ops-header">
      <div><h1><span class="ops-overview-title">Overview</span><span class="ops-infra-title">Infrastructure dashboard</span></h1>
      <p>${server ? "Hosted apps, dev instances and capacity across your Sandbox hosts." : "Local and remote Sandbox hosts, dev instances and capacity."}</p></div>
      <div class="ops-actions">${refresh}</div>
    </header>
    <div class="ops-overview-summary">
      <div class="ops-panel">${facts(stats)}</div>
      <p class="ops-inventory-status ops-muted" role="status">${esc(status)}</p>
    </div>
    ${hostResourcePanel(resourceName, resourceData, resourceName ? remotePath(resourceName) : "")}
    ${server ? liveHostedSection(server.name, serverData) : ""}
    <section class="ops-overview-hosts"><div class="ops-section-heading"><h2>Hosts</h2></div>
      <div class="ops-host-grid">${localCard}${remoteCard}</div>
    </section>
  </div></div>`;
}

export function localHostView(): string {
  const instances = store.data.instances;
  const running = instances.filter(instance => instance.running).length;
  const pending = instances.filter(instance => instance.pending && !instance.running).length;
  const stopped = Math.max(0, instances.length - running - pending);
  const server = thisServer();
  const inventory = server ? store.remote[server.name] : undefined;
  const hosted = inventory?.hosted_targets;
  const hostsApps = !!hosted?.total;
  const devEmpty = instances.length === 0;
  const known = store.localLoaded;
  const stats: Fact[] = [];
  if (server) stats.push(["Hosted apps", hosted?.total ?? "Unknown"], ["Hosted running", hosted?.running ?? "Unknown"]);
  stats.push(["Dev instances", known ? instances.length : "Unknown"], ["Dev running", known ? running : "Unknown"]);
  if (!server || !devEmpty) stats.push(["Stopped", known ? stopped : "Unknown"], ["Pending", known ? pending : "Unknown"]);
  const rows = instances.length ? instances.map(instance => `<li><a href="${instancePath(instance.name)}" data-link class="ops-instance-item">
    <span><strong>${esc(instance.name)}</strong><small>${esc(instance.project || "Local project")} · ${esc(instance.server || "Server unknown")}</small></span>
    ${instance.pending ? badge("Pending", "warn") : instance.running ? badge("Running", "good") : badge("Stopped", "quiet")}
  </a></li>`).join("") : "";
  const newButton = server && devEmpty ? "" : '<a href="/create" data-link class="ops-button ops-button--primary">New instance</a>';
  const empty = !known ? "Loading dev instances…"
    : store.sync.error ? "Dev instance inventory could not be refreshed."
    : server ? "No Sandbox dev instances on this server." : "No local instances yet.";
  const devSection = `<section><div class="ops-section-heading"><h2>Sandbox dev instances</h2>${newButton}</div>
    <div class="ops-panel">${rows ? `<ul class="ops-instance-list">${rows}</ul>` : `<p class="ops-card ops-muted">${empty}</p>`}</div></section>`;
  const hostedSection = server ? hostedTargetsSection(server.name, hosted, !inventory) : "";
  return `<div class="${theme.page} ops-page"><div class="${theme.shell} ops-shell">
    <header class="ops-header"><div><h1>${server ? "This server" : "This machine"}</h1>
      <p>${server ? "Sandbox dev instances and hosted apps on this server." : "Local Sandbox instances and lifecycle controls."}</p></div>
      ${server ? `<div class="ops-actions"><a href="${hostingPath()}" data-link class="ops-button">Stacks &amp; sites</a><a href="${remotePath(server.name)}" data-link class="ops-button">Resources</a></div>` : ""}
    </header>
    <div class="ops-panel">${facts(stats)}</div>
    ${server ? hostResourcePanel(server.name, inventory, remotePath(server.name)) : ""}
    ${hostsApps ? hostedSection + devSection : devSection + hostedSection}
  </div></div>`;
}
