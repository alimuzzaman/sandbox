import { esc } from "../dom";
import type { RemoteInventory, ResourceRow } from "../types";
import { localHostPath, remoteInstancePath, remotePath } from "../router";
import { remoteLabel, store } from "../state";
import { theme } from "../theme";
import { hostedTargetsSection } from "./hosting";
import { CPU_LABEL, CPU_TITLE, folderScan, snapshotLabel, storageEvidenceNotes } from "../ui/hostlabels";

const reading = (value?: number | null, max = Number.POSITIVE_INFINITY): number | null =>
  typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= max ? value : null;

export const formatResourceBytes = (value?: number | null): string => {
  let amount = reading(value);
  if (amount === null) return "unknown";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let unit = 0;
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024;
    unit++;
  }
  return `${amount.toFixed(unit > 1 ? 1 : 0)} ${units[unit]}`;
};
const bytes = formatResourceBytes;
const number = (value?: number | null): string =>
  value == null || !Number.isFinite(value) ? "unknown" : String(value);

function utilization(used?: number | null, total?: number | null): number | null {
  const capacity = reading(total);
  const measured = reading(used, capacity ?? 0);
  return capacity && measured !== null ? measured / capacity * 100 : null;
}

const formatPercent = (value: number | null): string =>
  value === null ? "unknown" : `${Number(value.toFixed(1))}%`;
const cpuPercent = (value?: number | null): string =>
  reading(value) === null ? "unknown" : `${value}%`;

type HostReading = { load: number | null; memory: number | null; disk: number | null };
type HostSample = HostReading & { at: number };
type ReceivedInventory = RemoteInventory & { panel_received_at?: number };
const maxSamples = 32;
const maxHistoryHosts = 24;
const historyWindow = 2 * 60 * 60 * 1000;
const maxLineGap = 2 * 60 * 1000;
const hostHistory = new Map<string, HostSample[]>();

export function hostMetricValues(data?: RemoteInventory): HostReading {
  const host = data?.ok !== false && data?.evidence_status !== "unavailable" ? data?.host : undefined;
  return {
    load: reading(host?.load_1m),
    memory: reading(host?.memory_used_percent, 100),
    disk: utilization(host?.disk_used_bytes, host?.disk_total_bytes),
  };
}

// Capture every inventory response, including identical readings from successive polls.
// The wire payload has no timestamp for these host measurements.
export function recordHostInventory(name: string, data: RemoteInventory, receivedAt = Date.now()): ReceivedInventory {
  const previous = hostHistory.get(name) || [];
  const history = previous.filter(sample => sample.at < receivedAt && sample.at >= receivedAt - historyWindow);
  history.push({ at: receivedAt, ...hostMetricValues(data) });
  hostHistory.delete(name);
  hostHistory.set(name, history.slice(-maxSamples));
  if (hostHistory.size > maxHistoryHosts) {
    const oldest = hostHistory.keys().next().value;
    if (oldest !== undefined) hostHistory.delete(oldest);
  }
  return { ...data, panel_received_at: receivedAt };
}

function receiptTime(at: number, short = false): string {
  const time = new Date(at);
  const label = time.toLocaleString(undefined, {
    ...(short ? {} : { month: "short", day: "numeric" }),
    hour: "numeric", minute: "2-digit", second: "2-digit",
  });
  return `<time datetime="${time.toISOString()}" title="${esc(time.toLocaleString())}">${esc(label)}</time>`;
}

function historyPlot(history: HostSample[], key: keyof HostReading): string {
  if (!history.some(sample => sample[key] !== null)) {
    return `<div class="ops-chart-empty">${history.length ? "No readings available" : "No history collected"}</div>`;
  }
  const max = key === "load" ? Math.max(1, Math.ceil(Math.max(...history.map(sample => sample.load ?? 0)))) : 100;
  const first = history[0].at;
  const last = history[history.length - 1].at;
  const width = 300;
  const height = 100;
  const inset = 3;
  const coordinate = (at: number, value: number): [number, number] => {
    const x = first === last ? width / 2 : inset + (at - first) / (last - first) * (width - 2 * inset);
    const y = height - inset - value / max * (height - 2 * inset);
    return [Number(x.toFixed(2)), Number(y.toFixed(2))];
  };
  const marks = history.map((sample, i) => {
    const value = sample[key];
    if (value === null) return "";
    const [x, y] = coordinate(sample.at, value);
    const dot = `<circle cx="${x}" cy="${y}" r="2.4" vector-effect="non-scaling-stroke"/>`;
    const previous = history[i - 1];
    const previousValue = previous?.[key];
    if (previousValue == null || sample.at - previous.at > maxLineGap) return dot;
    const [x1, y1] = coordinate(previous.at, previousValue);
    return `<line class="ops-chart-series" x1="${x1}" x2="${x}" y1="${y1}" y2="${y}" vector-effect="non-scaling-stroke"/>${dot}`;
  }).join("");
  const ticks = [1, 0.75, 0.5, 0.25, 0];
  return `<div class="ops-chart" aria-hidden="true">
      <div class="ops-chart-y">${ticks.map(fraction => `<span>${fraction * max}${key === "load" ? "" : "%"}</span>`).join("")}</div>
      <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">${ticks.map(fraction => {
        const y = height - inset - fraction * (height - 2 * inset);
        return `<line class="ops-chart-grid" x2="${width}" y1="${y}" y2="${y}" vector-effect="non-scaling-stroke"/>`;
      }).join("")}${marks}</svg>
      <div class="ops-chart-x">${receiptTime(first, true)}${first === last ? "" : receiptTime(last, true)}</div>
    </div>`;
}

export function hostResourcePanel(name?: string, data?: ReceivedInventory, hostHref = ""): string {
  const history = name ? hostHistory.get(name) || [] : [];
  const current = hostMetricValues(data);
  const host = data?.host;
  const pressure = data?.storage?.reclaim?.capacity_pressure?.level;
  const memoryTotal = reading(host?.memory_total_mb);
  const panels: Array<{ key: keyof HostReading; label: string; value: string; note: string; warn?: boolean }> = [
    { key: "load", label: "CPU load", value: number(current.load), note: "One-minute load average" },
    { key: "memory", label: "Memory usage", value: formatPercent(current.memory),
      note: memoryTotal && current.memory !== null ? `Of ${bytes(memoryTotal * 1024 ** 2)} RAM` : "Host RAM" },
    { key: "disk", label: "Disk usage", value: formatPercent(current.disk),
      note: current.disk === null ? "Root filesystem" : `${bytes(host?.disk_used_bytes)} used of ${bytes(host?.disk_total_bytes)}`,
      warn: pressure === "warning" || pressure === "critical" },
  ];
  const source = name ? esc(remoteLabel(name)) : "";
  const hostLabel = hostHref && source ? `<a class="ops-link" href="${esc(hostHref)}" data-link>${source}</a>` : source;
  const received = data?.panel_received_at;
  const time = received !== undefined ? `Last received ${receiptTime(received)}` : data ? "Receipt time unavailable"
    : name ? "Awaiting a host snapshot" : "No host resource feed available";
  const historyRows = [...history].reverse().map(sample =>
    `<tr><td>${receiptTime(sample.at)}</td><td>${number(sample.load)}</td><td>${formatPercent(sample.memory)}</td><td>${formatPercent(sample.disk)}</td></tr>`).join("");
  return `<section class="ops-resources" aria-label="Host resources">
    <div class="ops-section-heading"><h2>Host resources${hostLabel ? ` <span class="ops-host-source">${hostLabel}</span>` : ""}</h2>
      <p>${time}${data?.evidence_status === "partial" ? " · some values unknown" : ""}</p></div>
    <div class="ops-metric-grid">${panels.map(panel => `<article class="ops-panel ops-metric ops-metric--${panel.key}${panel.warn ? " ops-metric--warn" : ""}">
      <h3>${panel.label}</h3><div class="ops-metric-value" data-known="${current[panel.key] !== null}">${esc(panel.value)}</div>
      <p class="ops-muted">${esc(panel.note)}</p>${historyPlot(history, panel.key)}
    </article>`).join("")}</div>
    ${history.length ? `<details class="ops-samples" id="host-resource-history"><summary>Recent readings <span>${history.length}</span></summary>
      <p class="ops-muted">Times show when this tab received each snapshot.</p>
      <div class="ops-table-scroll" tabindex="0" role="region" aria-label="Host reading history"><table class="ops-table"><thead><tr><th scope="col">Received</th><th scope="col">CPU load (1m)</th><th scope="col">Memory</th><th scope="col">Disk</th></tr></thead><tbody>${historyRows}</tbody></table></div></details>` : ""}
  </section>`;
}

const metric = (label: string, value: string, note = "") => `<div class="ops-stat">
  <div class="ops-stat-label">${esc(label)}</div>
  <div class="ops-stat-value">${esc(value)}</div>
  ${note ? `<p class="ops-muted">${esc(note)}</p>` : ""}</div>`;

// Open sections and focused controls survive polling because page redraws patch in place.
function fold(id: string, title: string, note: string, body: string, open = false): string {
  return `<details id="${id}" class="ops-panel ops-fold"${open ? " open" : ""}>
    <summary><span aria-hidden="true" class="ops-chevron"></span><h2>${esc(title)}</h2>${note ? `<span class="ops-muted">${esc(note)}</span>` : ""}</summary>
    <div class="ops-fold-body">${body}</div></details>`;
}

function dataTable<T>(label: string, rows: T[], columns: Array<[string, (row: T) => string, string?]>, empty: string): string {
  const body = rows.length ? rows.map(row => `<tr>${columns.map(([, format]) => `<td>${format(row)}</td>`).join("")}</tr>`).join("")
    : `<tr><td colspan="${columns.length}" class="ops-muted">${esc(empty)}</td></tr>`;
  const headers = columns.map(([heading, , tip]) =>
    `<th scope="col"${tip ? ` title="${esc(tip)}"` : ""}>${esc(heading)}</th>`).join("");
  return `<div class="ops-table-scroll" tabindex="0" role="region" aria-label="${esc(label)}"><table class="ops-table"><thead><tr>${headers}</tr></thead><tbody>${body}</tbody></table></div>`;
}

function resourceTable(title: string, rows: ResourceRow[], columns: Array<[string, (row: ResourceRow) => string, string?]>, empty: string): string {
  const formatted: typeof columns = columns.map(([label, format, tip]) => [label, row => esc(format(row)), tip]);
  return `<section class="ops-panel ops-card"><div class="ops-section-heading"><h3>${esc(title)}</h3><p>${rows.length ? `${rows.length} observed` : ""}</p></div>
    ${dataTable(title, rows, formatted, empty)}</section>`;
}

function capacityPanel(data: RemoteInventory): string {
  const available = data.ok !== false && data.evidence_status !== "unavailable";
  const storage = available ? data.storage : undefined;
  const host = available ? data.host : undefined;
  // Storage evidence can be cached while the host snapshot is fresh. Keep each
  // set of capacity totals together so a report never mixes observation times.
  const fromStorage = !!storage?.capacity;
  const capacity = storage?.capacity ?? {
    used_bytes: host?.disk_used_bytes, available_bytes: host?.disk_free_bytes, total_bytes: host?.disk_total_bytes,
  };
  const percent = utilization(capacity.used_bytes, capacity.total_bytes);
  const pressure = storage?.reclaim?.capacity_pressure?.level;
  const lowSpace = pressure === "warning" || pressure === "critical";
  const age = reading(storage?.observed_age_seconds);
  const source = fromStorage
    ? age === null ? "Storage snapshot" : age < 60 ? "Storage snapshot · under 1 min old" : `Storage snapshot · ${Math.floor(age / 60)} min old`
    : "Root filesystem · host snapshot";
  return `<div class="ops-panel ops-card ops-capacity${lowSpace ? " ops-capacity--warn" : ""}">
    <div class="ops-section-heading"><h3>Disk capacity</h3><p>${source}</p></div>
    <p class="ops-capacity-number">${esc(formatPercent(percent))}${percent === null ? "" : " used"}</p>
    ${percent === null ? "" : `<div class="ops-capacity-track"><meter min="0" max="100" value="${percent}" aria-label="Disk used">${esc(formatPercent(percent))}</meter></div>`}
    <dl class="ops-capacity-facts">
      <div><dt>Used</dt><dd>${esc(bytes(capacity.used_bytes))}</dd></div>
      <div><dt>Available</dt><dd>${esc(bytes(capacity.available_bytes))}</dd></div>
      <div><dt>Total</dt><dd>${esc(bytes(capacity.total_bytes))}</dd></div>
    </dl>
    ${lowSpace ? `<p class="ops-notice" role="status">${pressure === "critical" ? "Disk space is critically low." : "Available space is below the warning threshold."}</p>` : ""}
  </div>`;
}

function storageSection(name: string, data: RemoteInventory, busy: boolean): string {
  const storage = data.storage;
  const rec = storage?.reconciliation;
  const idx = storage?.directory_index;
  const findings = storage?.top_findings || [];
  const reclaim = storage?.reclaim;
  const routine = storage?.routine;
  const volume = reclaim?.volumes;
  const tierEntries = Object.entries(reclaim?.tiers || {});
  const scan = folderScan(idx, storage?.index_refresh);
  const evidenceNotes = storageEvidenceNotes(storage);
  const scanned = (value?: number | null): string => scan.measured ? bytes(value) : "not measured yet";
  const routineBroken = routine?.enabled && routine.unit_healthy === false;
  const disabled = busy ? "disabled" : "";
  const attribution = storage?.status === "pending" ? "Storage checks still running"
    : storage?.attribution_status === "complete" ? "Attribution complete"
    : storage?.attribution_status === "partial" ? "Attribution incomplete" : "Attribution unknown";

  const breakdown = `${rec ? `<div class="ops-stats">
    ${metric("Accounted for", scanned(rec.accounted_bytes))}
    ${metric("Not explained", scanned(rec.residual_unexplained_bytes))}
    ${metric("Indexed folders", scanned(rec.directory_allocated_bytes))}
    ${metric("Deleted, still open", bytes(rec.deleted_open_bytes), "Files still held by a process")}
  </div>` : `<p class="ops-muted">No storage reconciliation reported.</p>`}
  ${reclaim?.classes?.length ? `<div class="ops-evidence-section"><h3>Deployed source copies</h3>
    ${dataTable("Deployed source copies", reclaim.classes, [
      ["Class", row => esc(row.class)],
      ["Count", row => `${esc(number(row.count))}${row.unmeasured ? ` <span class="ops-muted">(${esc(row.unmeasured)} not measured)</span>` : ""}`],
      ["Tier", row => esc(row.tier || "protected")],
      ["Size", row => esc(bytes(row.bytes))],
    ], "")}
  </div>` : ""}
  ${findings.length ? `<div class="ops-evidence-section"><h3>Largest storage users</h3>
    ${dataTable("Largest storage users", findings, [
      ["Location", row => `<code class="ops-break">${esc(row.display_name)}</code>`],
      ["Kind", row => esc(row.kind)],
      ["Guidance", row => esc(row.guidance.replace(/_/g, " "))],
      ["Size", row => esc(bytes(row.observed_bytes))],
    ], "")}
  </div>` : ""}
  <p class="ops-muted ops-evidence-section">Container and folder measurements can overlap.</p>`;

  const cleanup = `<article class="ops-panel ops-card ops-cleanup-card">
    <div class="ops-section-heading"><h3>Cleanup</h3>
      <button type="button" class="ops-button" ${disabled} data-page-action="open-cleanup" data-remote="${esc(name)}">Review cleanup plan</button>
    </div>
    ${tierEntries.length || volume ? `<dl class="ops-cleanup-estimates">
      ${tierEntries.map(([tier, info]) => `<div><dt>${esc(tier === "all" ? "All expired" : tier === "safe" ? "Safe" : tier === "tmp" ? "Temporary" : tier)}</dt>
        <dd>${esc(bytes(info?.bytes))} <span class="ops-muted">(${esc(number(info?.candidates ?? info?.count))})</span></dd></div>`).join("")}
      ${volume ? `<div><dt>Unused volumes</dt><dd>${esc(bytes(volume.eligible_bytes))} <span class="ops-muted">(${esc(number(volume.eligible))})</span></dd></div>` : ""}
      </dl><p class="ops-muted">Estimates only. Tiers overlap.${reclaim?.truncated ? " The scan was limited." : ""}${reclaim?.unmeasured_count ? ` ${esc(reclaim.unmeasured_count)} sizes unmeasured.` : ""}</p>`
      : `<p class="ops-muted">Cleanup estimates are unavailable. A plan checks eligible targets before removal.</p>`}
    <div class="ops-cleanup-schedule">
      <h4>Scheduled cleanup</h4>
      <p>${routine ? routine.enabled ? `On · ${esc(routine.cadence || "cadence unknown")}` : "Off" : "Unknown"}${routine?.exclusions_count ? ` · ${esc(routine.exclusions_count)} exclusions` : ""}</p>
      ${routine?.last_run?.outcome ? `<p class="ops-muted">Last run · ${esc(routine.last_run.outcome)}${routine.last_run.bytes_reclaimed != null ? ` · ${esc(bytes(routine.last_run.bytes_reclaimed))} reclaimed` : ""}</p>` : ""}
      ${routineBroken ? `<div role="alert" class="ops-notice">Cleanup service is unhealthy${routine.exec_exists === false ? " (missing binary)" : ""}${routine.result ? ` · ${esc(routine.result)}` : ""}. Run <code>sb resources routine --refresh</code> or activate a fixed release.</div>` : ""}
    </div>
  </article>`;

  return `<section id="storage" class="ops-storage" aria-labelledby="host-storage-heading">
    <div class="ops-section-heading"><h2 id="host-storage-heading">Storage &amp; cleanup</h2><p>${attribution}</p></div>
    <div class="ops-storage-grid">${capacityPanel(data)}${cleanup}</div>
    <div class="ops-storage-evidence"><p class="ops-muted">${esc(scan.note)}</p>
      ${evidenceNotes.length ? `<div class="ops-notice"><h3>Incomplete storage checks</h3><ul>${evidenceNotes.map(note => `<li>${esc(note)}</li>`).join("")}</ul></div>` : ""}
    </div>
    ${fold("remote-storage-breakdown", "Storage breakdown", idx?.source ? `Index source · ${idx.source}` : "", breakdown, true)}
  </section>`;
}

export function remoteView(name: string, data?: RemoteInventory, selectedInstance?: string, storageOnly = false): string {
  const remote = store.data.remotes.find(entry => entry.name === name);
  const local = !!remote?.local;
  const label = esc(remoteLabel(name));
  const busy = !!store.remoteBusy[name];
  const disabled = busy ? "disabled" : "";
  const remoteAttr = `data-remote="${esc(name)}"`;
  const tone = data?.evidence_status === "complete" ? "good" : data?.evidence_status === "partial" ? "warn" : "quiet";
  const evidence = data ? `<span class="ops-badge" data-tone="${tone}">${esc(snapshotLabel(data.evidence_status, data.scan_mode))}</span>` : "";
  const back = storageOnly ? `<a href="${remotePath(name)}" data-link class="ops-link">Host overview</a>`
    : local ? `<a href="${localHostPath()}" data-link class="ops-link">Dev instances and hosted apps</a>` : "";
  const header = `<header class="ops-header"><div>
      <h1>${storageOnly ? "Storage" : label}</h1>
      <div class="ops-header-meta">${storageOnly ? `<span>${label}</span>` : ""}${evidence}${back}</div>
    </div>
    <div class="ops-actions">
      ${storageOnly ? "" : `<a href="${remotePath(name)}/storage" data-link class="ops-button">Storage</a>`}
      ${busy ? '<span role="status" class="ops-muted">Refreshing…</span>' : ""}
      <button type="button" ${disabled} class="ops-button" data-page-action="refresh-remote" ${remoteAttr}>Refresh</button>
      ${data ? `<button type="button" ${disabled} class="ops-button ops-button--primary" title="Re-reads storage and container attribution, and starts a fresh folder scan on the server" data-page-action="refresh-remote" ${remoteAttr} data-scan-mode="deep">Full rescan</button>` : ""}
    </div></header>`;

  const page = (content: string): string => `<div class="${theme.page} ops-page"><div class="${theme.shell} ops-shell">${header}${content}</div></div>`;
  if (!data) {
    const message = busy || (!store.sync?.error && remote?.control_ready !== false)
      ? `Waiting for ${label}'s first snapshot…`
      : `No snapshot available for ${label}. Check the host connection and refresh.`;
    return page(`<p class="ops-panel ops-card ops-muted" role="status">${message}</p>`);
  }
  const warnings = data.partial_reasons?.length ? `<div role="status" class="ops-notice">Some values could not be read: ${esc(data.partial_reasons.join(", "))}.</div>` : "";
  const storage = storageSection(name, data, busy);
  if (storageOnly) return page(warnings + storage);
  const reasons = data.partial_reasons || [];
  const instances = reasons.includes("instance_inventory_unavailable") ? undefined : data.instances;
  const hosted = reasons.includes("hosted_target_inventory_unavailable") ? undefined : data.hosted_targets;
  const perInstance = data.per_instance_usage || [];
  const instanceUsageRows = (instances?.rows || []).map(instance => ({
    ...perInstance.find(row => row.name === instance.name), ...instance,
  }));
  const apps = data.process_view?.apps || [];
  const processes = data.process_view?.processes || [];
  const containers = data.containers?.rows || [];
  const containerCountsKnown = data.containers?.status === "complete" || containers.length > 0;
  const selectedUsage = selectedInstance ? perInstance.find(row => row.name === selectedInstance) : undefined;
  const selectedMeta = selectedInstance ? instances?.rows.find(row => row.name === selectedInstance) : undefined;
  const instanceDetail = selectedInstance ? `<section class="ops-panel ops-card"><div class="ops-section-heading">
    <h2>${esc(selectedInstance)}</h2><a href="${remotePath(name)}" data-link class="ops-link">Back to host</a></div>
    <p class="ops-muted">${esc(selectedMeta?.project || "Project unavailable")} · ${esc(selectedMeta?.server || "Server unknown")} · read only</p>
    <div class="ops-stats">
      ${metric("State", selectedMeta ? selectedMeta.running ? "Running" : "Stopped" : "Unknown")}
      ${metric("RAM", bytes(selectedUsage?.container_count ? selectedUsage.memory_used_bytes : null))}
      ${metric("CPU", cpuPercent(selectedUsage?.container_count ? selectedUsage.cpu_percent : null))}
      ${metric("Containers", number(containerCountsKnown ? selectedUsage?.container_count : null))}
    </div><p class="ops-muted">Resource values come from containers matched to this instance.</p>
  </section>` : "";
  const summary = `<div class="ops-panel ops-stats">
    ${metric("Hosted apps", number(hosted?.total), hosted ? `${number(hosted.running)} running` : "")}
    ${metric("Dev instances", number(instances?.total), instances ? `${instances.running} running · ${instances.stopped} stopped` : "")}
    ${metric("Active jobs", number(data.jobs?.active), `${number(data.jobs?.queued)} queued`)}
    ${metric("Containers", containerCountsKnown ? String(containers.length) : "unknown", data.containers?.status || "Unavailable")}
  </div>`;
  const detailMetrics = `<div class="ops-stats">
    ${metric("Storage attribution", data.storage?.attribution_status || "unknown", data.storage?.status || "Unavailable")}
    ${metric("Unmatched containers", number(containerCountsKnown ? data.unattributed_containers?.length : null), "No confident app or instance match")}
  </div>`;
  const devTable = `<section><div class="ops-section-heading"><h2>Sandbox dev instances</h2></div>
    <div class="ops-panel">${dataTable("Sandbox dev instances", instanceUsageRows, [
      ["Instance", row => `<a class="ops-link" data-link href="${remoteInstancePath(name, row.name)}">${esc(row.name)}</a>`],
      ["State", row => row.running ? "Running" : "Stopped"],
      ["RAM", row => esc(bytes(row.container_count ? row.memory_used_bytes : null))],
      [CPU_LABEL, row => esc(cpuPercent(row.container_count ? row.cpu_percent : null)), CPU_TITLE],
      ["Container match", row => esc(row.attribution_status || "unattributed")],
    ], instances ? "No Sandbox dev instances on this host." : "Dev instance inventory unavailable.")}</div></section>`;
  const processTables = `<div class="ops-process-grid">
    ${resourceTable("Apps", apps, [
      ["App", row => String(row.name || "unknown")], ["Processes", row => number(row.process_count)],
      ["RSS", row => bytes(row.rss_bytes)], ["CPU avg", row => cpuPercent(row.cpu_percent)],
    ], data.process_view?.status || "Process view unavailable")}
    ${resourceTable("Processes", processes.slice(0, 50), [
      ["PID", row => number(row.pid)], ["Name", row => String(row.name || "unknown")],
      ["RSS", row => bytes(row.rss_bytes)], ["CPU avg", row => cpuPercent(row.cpu_percent)],
    ], "No process rows")}
    ${resourceTable("Containers", containers, [
      ["Container", row => String(row.name || "unknown")], ["Memory", row => bytes(row.memory_used_bytes)],
      ["Memory %", row => cpuPercent(row.memory_percent)], [CPU_LABEL, row => cpuPercent(row.cpu_percent), CPU_TITLE],
    ], data.containers?.status || "Container view unavailable")}
  </div>`;
  return page(`${warnings}${instanceDetail}${hostResourcePanel(name, data)}${summary}
    ${hostedTargetsSection(name, hosted)}${devTable}${storage}
    ${fold("remote-more-measurements", "More measurements", "", detailMetrics)}
    ${fold("remote-processes", "Apps, processes and containers", `${apps.length} apps · ${processes.length} processes · ${containers.length} containers`, processTables)}`);
}

export function storageView(name: string, data?: RemoteInventory): string {
  return remoteView(name, data, undefined, true);
}
