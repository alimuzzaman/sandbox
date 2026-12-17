import { esc } from "../dom";
import type { RemoteInventory, ResourceRow } from "../types";
import { localHostPath, remoteInstancePath, remotePath } from "../router";
import { remoteLabel, store } from "../state";
import { theme } from "../theme";
import { hostRail } from "./hosts";
import { hostedTargetsSection } from "./hosting";
import { CPU_LABEL, CPU_TITLE, folderScan, snapshotLabel, storageEvidenceNotes } from "../ui/hostlabels";

const bytes = (value?: number | null): string => {
  if (value == null) return "unknown";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let n = Math.max(0, value), unit = 0;
  while (n >= 1024 && unit < units.length - 1) { n /= 1024; unit++; }
  return `${n.toFixed(unit > 1 ? 1 : 0)} ${units[unit]}`;
};
const number = (value?: number | null): string =>
  value == null || !Number.isFinite(value) ? "unknown" : String(value);
const metric = (label: string, value: string, note = "") => `<div class="${theme.panel} p-4">
  <div class="${theme.label}">${esc(label)}</div>
  <div class="mt-1 text-[20px] font-semibold tabular-nums text-neutral-900 dark:text-white">${esc(value)}</div>
  ${note ? `<div class="mt-1 text-[11px] ${theme.quiet}">${esc(note)}</div>` : ""}</div>`;

// A collapsed section for detail most visits do not need. Its open state
// survives polls because redraws patch the page in place.
function fold(id: string, title: string, note: string, body: string): string {
  return `<details id="${id}" class="group ${theme.panel}"><summary class="flex cursor-pointer list-none items-center gap-2 px-5 py-3.5 focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500">
    <svg aria-hidden="true" class="h-4 w-4 shrink-0 text-neutral-400 transition-transform group-open:rotate-90" viewBox="0 0 24 24" fill="none"><path d="m9 6 6 6-6 6" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
    <h2 class="text-[13px] font-semibold">${esc(title)}</h2>${note ? `<span class="ml-auto text-[11px] ${theme.quiet}">${esc(note)}</span>` : ""}</summary>
    <div class="border-t border-neutral-200 p-4 dark:border-neutral-800">${body}</div></details>`;
}

function table(title: string, rows: ResourceRow[], columns: Array<[string, string, (row: ResourceRow) => string]>, empty: string): string {
  const body = rows.length ? rows.map(row => `<tr class="border-b border-brd/70 dark:border-brd-dark/70 last:border-0">${columns.map(([, , format]) => `<td class="py-2.5 pr-4 text-[12px] text-neutral-600 dark:text-neutral-300">${esc(format(row))}</td>`).join("")}</tr>`).join("") : `<tr><td colspan="${columns.length}" class="py-4 text-[12px] text-neutral-400">${esc(empty)}</td></tr>`;
  return `<section class="${theme.panel} p-4"><div class="flex items-center justify-between gap-3 mb-3"><h2 class="text-[13px] font-semibold">${esc(title)}</h2><span class="text-[11px] ${theme.quiet}">${rows.length} observed</span></div><div class="overflow-x-auto"><table class="w-full text-left"><thead><tr>${columns.map(([key, label]) => `<th scope="col" class="pb-2 pr-4 ${theme.label}">${esc(label || key)}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table></div></section>`;
}

export function remoteView(name: string, data?: RemoteInventory, selectedInstance?: string): string {
  if (!data) return `<div class="${theme.page}"><div class="${theme.shell}">${hostRail(name)}<div role="status" class="py-16 text-center text-neutral-500 dark:text-neutral-400 text-[13px]">Loading ${esc(remoteLabel(name))}…</div></div></div>`;
  const local = !!store.data.remotes.find(remote => remote.name === name)?.local;
  const instances = data.instances || { total: 0, running: 0, stopped: 0, rows: [] };
  const host = data.host || {};
  const storage = data.storage;
  const diskPct = host.disk_total_bytes ? Math.min(100, Math.max(0, (host.disk_used_bytes || 0) * 100 / host.disk_total_bytes)) : 0;
  const perInstance = (data.per_instance_usage || []) as ResourceRow[];
  const instanceUsageRows = instances.rows.map(instance => {
    const usage = perInstance.find(row => row.name === instance.name);
    return { ...usage, name: instance.name, running: instance.running };
  });
  const apps = (data.process_view?.apps || []) as ResourceRow[];
  const processes = (data.process_view?.processes || []) as ResourceRow[];
  const containers = (data.containers?.rows || []) as ResourceRow[];
  const refresh = esc(JSON.stringify(name));
  const busy = !!store.remoteBusy[name];
  const selectedUsage = selectedInstance ? perInstance.find(row => row.name === selectedInstance) : undefined;
  const selectedMeta = selectedInstance ? instances.rows.find(row => row.name === selectedInstance) : undefined;
  const instanceDetail = selectedInstance ? `<section class="${theme.panel} p-5"><div class="flex items-start justify-between gap-4"><div><div class="${theme.label}">${local ? "Instance" : "Remote instance"} · read only</div><h2 class="mt-1 text-[20px] font-semibold">${esc(selectedInstance)}</h2><p class="mt-1 text-[12px] ${theme.quiet}">${esc(selectedMeta?.project || "Project unavailable")} · ${esc(selectedMeta?.server || "server unknown")}</p></div><a href="${remotePath(name)}" data-link class="${theme.button}">Back to host</a></div><div class="mt-5 grid grid-cols-2 gap-3 sm:grid-cols-4">${metric("State", selectedMeta ? (selectedMeta.running ? "running" : "stopped") : "not reported")}${metric("RAM", bytes(selectedUsage?.memory_used_bytes))}${metric("CPU", `${number(selectedUsage?.cpu_percent)}%`)}${metric("Containers", number(selectedUsage?.container_count))}</div><p class="mt-4 text-[12px] ${theme.quiet}">Start, stop and other controls for this instance are not available from this view yet. Resource values come from the containers matched to it.</p></section>` : "";
  const storageSection = (() => {
    const rec = storage?.reconciliation;
    const idx = storage?.directory_index;
    const findings = storage?.top_findings || [];
    const reclaim = storage?.reclaim;
    const routine = storage?.routine;
    const routineBroken = !!(routine?.enabled && routine.unit_healthy === false);
    const tierEntries = Object.entries(reclaim?.tiers || {});
    const classRows = reclaim?.classes || [];
    // Technical detail stays one hover away instead of in the summary line.
    const technical = [`status ${storage?.status || "unavailable"}`, `attribution ${storage?.attribution_status || "unknown"}`,
      idx ? `index ${idx.source || "unknown"}${idx.complete ? ", complete" : ", partial"}${idx.stale ? ", stale" : ""}${idx.age_seconds != null ? `, ${Math.round(idx.age_seconds / 60)} min old` : ""}` : ""]
      .filter(Boolean).join(" · ");
    const scan = folderScan(idx, storage?.index_refresh);
    const evidenceNotes = storageEvidenceNotes(storage);
    const scanned = (value?: number | null): string => scan.measured ? bytes(value) : "not measured yet";
    const breakdown = `${rec ? `<p class="mb-3 text-[12px] ${theme.muted}">${esc(scan.note)}</p><div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div class="${theme.inset} p-3"><div class="${theme.label}">Accounted for</div><div class="mt-1 text-[15px] font-semibold tabular-nums">${esc(scanned(rec.accounted_bytes))}</div></div>
        <div class="${theme.inset} p-3"><div class="${theme.label}">Not explained</div><div class="mt-1 text-[15px] font-semibold tabular-nums">${esc(scanned(rec.residual_unexplained_bytes))}</div></div>
        <div class="${theme.inset} p-3"><div class="${theme.label}">Indexed folders</div><div class="mt-1 text-[15px] font-semibold tabular-nums">${esc(scanned(rec.directory_allocated_bytes))}</div></div>
        <div class="${theme.inset} p-3" title="Space held by deleted files that a process still has open"><div class="${theme.label}">Deleted, still open</div><div class="mt-1 text-[15px] font-semibold tabular-nums">${esc(bytes(rec.deleted_open_bytes))}</div></div>
      </div>` : ""}
      ${tierEntries.length ? `<div class="mt-4 flex flex-wrap gap-2 text-[12px]">${tierEntries.map(([tier, info]) => `<span class="${theme.inset} px-2.5 py-1 tabular-nums" title="Cleanup tier ${esc(tier)}"><span class="font-semibold">${esc(tier)}</span>: ${esc(bytes(info?.bytes))} (${esc(String(info?.candidates ?? info?.count ?? 0))})</span>`).join("")}${reclaim?.volumes ? `<span class="${theme.inset} px-2.5 py-1 tabular-nums" title="Orphaned Docker volumes"><span class="font-semibold">unused volumes</span>: ${esc(bytes(reclaim.volumes.eligible_bytes))} (${esc(String(reclaim.volumes.eligible))})</span>` : ""}</div>` : ""}
      ${classRows.length ? `<div class="mt-4"><div class="${theme.label} mb-2" title="Managed deploy-src checkouts used by remote deploys">Deployed source copies</div><div class="overflow-x-auto"><table class="w-full text-left"><thead><tr><th class="pb-1.5 pr-4 ${theme.label}">Class</th><th class="pb-1.5 pr-4 ${theme.label}">Count</th><th class="pb-1.5 pr-4 ${theme.label}">Tier</th><th class="pb-1.5 text-right ${theme.label}">Size</th></tr></thead><tbody>${classRows.map(row => `<tr class="border-t border-neutral-200 dark:border-neutral-800"><td class="py-1.5 pr-4 text-[12px] font-medium">${esc(row.class)}</td><td class="py-1.5 pr-4 text-[12px] tabular-nums">${esc(String(row.count))}${row.unmeasured ? ` <span class="${theme.quiet}">(${esc(String(row.unmeasured))} not measured)</span>` : ""}</td><td class="py-1.5 pr-4 text-[12px] ${theme.quiet}">${esc(row.tier || "protected")}</td><td class="py-1.5 text-right text-[12px] tabular-nums">${esc(bytes(row.bytes))}</td></tr>`).join("")}</tbody></table></div></div>` : ""}
      ${findings.length ? `<div class="mt-4"><div class="${theme.label} mb-2">Largest storage users</div><div class="overflow-x-auto"><table class="w-full text-left"><thead><tr><th class="pb-1.5 pr-4 ${theme.label}">Location</th><th class="pb-1.5 pr-4 ${theme.label}">Kind</th><th class="pb-1.5 pr-4 ${theme.label}">Guidance</th><th class="pb-1.5 text-right ${theme.label}">Size</th></tr></thead><tbody>${findings.map(row => `<tr class="border-t border-neutral-200 dark:border-neutral-800"><td class="py-1.5 pr-4 font-mono text-[11px] break-all">${esc(row.display_name)}</td><td class="py-1.5 pr-4 text-[12px] ${theme.quiet}">${esc(row.kind)}</td><td class="py-1.5 pr-4 text-[12px] ${theme.quiet}">${esc(row.guidance)}</td><td class="py-1.5 text-right text-[12px] tabular-nums">${esc(bytes(row.observed_bytes))}</td></tr>`).join("")}</tbody></table></div></div>` : ""}
      ${evidenceNotes.length ? `<div class="mt-4 text-[12px] ${theme.muted}">
        <p class="font-medium">Incomplete storage checks</p>
        <ul class="mt-1 list-disc pl-4">${evidenceNotes.map(note => `<li>${esc(note)}</li>`).join("")}</ul>
      </div>` : ""}`;
    return `<section class="space-y-3">
      <div class="${theme.panel} p-5 space-y-3">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 class="text-[14px] font-semibold">Storage &amp; cleanup</h2>
            <p class="mt-1 text-[12px] ${theme.muted}" title="${esc(technical)}">${esc(bytes(storage?.capacity?.used_bytes))} used · ${esc(bytes(storage?.capacity?.available_bytes))} available</p>
          </div>
          <button type="button" ${busy ? "disabled" : ""} class="${theme.button}" onclick="sb.openCleanup(${refresh})">Clean up storage</button>
        </div>
        ${routineBroken ? `<div role="alert" class="rounded-lg border border-rose-300 bg-rose-50 px-3.5 py-2.5 text-[12px] text-rose-900 dark:border-rose-800 dark:bg-rose-950 dark:text-rose-100">Scheduled cleanup routine is enabled (${esc(routine?.cadence || "scheduled")}) but its systemd unit is unhealthy${routine?.exec_exists === false ? " (missing binary)" : ""}${routine?.result ? ` · result ${esc(routine.result)}` : ""}. Run <code>sb resources routine --refresh</code> or activate a fixed release.</div>` : ""}
        ${routine ? `<div class="text-[12px] ${theme.quiet}">Scheduled cleanup: ${routine.enabled ? `on (${esc(routine.cadence || "scheduled")})` : "off"}${routine.exclusions_count ? ` · ${esc(String(routine.exclusions_count))} exclusions` : ""}${routine.last_run?.outcome ? ` · last run ${esc(routine.last_run.outcome)}${routine.last_run.bytes_reclaimed ? ` (${esc(bytes(routine.last_run.bytes_reclaimed))} freed)` : ""}` : ""}</div>` : ""}
      </div>
      ${fold("remote-storage-breakdown", "Storage breakdown", technical, breakdown)}
    </section>`;
  })();
  const status = busy ? `<span role="status" class="mr-1 text-[12px] ${theme.quiet}">Refreshing…</span>` : "";
  const subtitle = snapshotLabel(data.evidence_status, data.scan_mode);
  const backToInstances = local ? ` · <a href="${localHostPath()}" data-link class="text-blue-700 hover:underline dark:text-blue-300">Dev instances and hosted apps</a>` : "";
  const header = `<header class="space-y-4">${hostRail(name)}<div class="flex flex-col gap-4 md:flex-row md:items-end"><div class="flex-1"><div class="${theme.label}">${local ? "Sandbox server · resources" : "Remote host"}</div><h1 class="mt-1 text-[26px] font-semibold tracking-tight">${esc(remoteLabel(name))}</h1><p class="mt-1 text-[12px] ${theme.muted}"><span title="Evidence ${esc(data.evidence_status)} · ${esc(data.scan_mode || "fast")} scan">${esc(subtitle)}</span>${backToInstances}</p></div><div class="flex flex-wrap items-center gap-2">${status}<button ${busy ? "disabled" : ""} class="${theme.button}" onclick="sb.refreshRemote(${refresh})">Refresh</button><button ${busy ? "disabled" : ""} class="${theme.primary}" title="Slower: re-reads storage, matches containers to instances again and starts a new folder scan on the server" onclick="sb.refreshRemote(${refresh},true)">Full rescan</button></div></div></header>`;
  const partial = data.partial_reasons?.length ? `<div role="status" class="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-[12px] text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100">Some values could not be read: ${esc(data.partial_reasons.join(", "))}. Unknown values are not counted as zero.</div>` : "";
  const disk = `<section class="${theme.panel} p-5"><div class="flex items-end justify-between gap-3"><div><div class="${theme.label}">Disk</div><div class="mt-1 text-[18px] font-semibold">${bytes(host.disk_used_bytes)} used <span class="font-normal ${theme.quiet}">of ${bytes(host.disk_total_bytes)}</span></div></div><div class="text-right text-[12px] ${theme.quiet}">${bytes(host.disk_free_bytes)} free</div></div><div class="mt-4 h-3 overflow-hidden rounded-full bg-neutral-200 dark:bg-neutral-800"><div class="h-full bg-blue-700" style="width:${diskPct}%"></div></div><div class="mt-2 text-[11px] ${theme.quiet}">Container values overlap host capacity and are not additive.</div></section>`;
  const primaryMetrics = `<div class="grid grid-cols-2 gap-3 lg:grid-cols-3 xl:grid-cols-5">${metric("Hosted apps", data.hosted_targets ? String(data.hosted_targets.total) : "unknown", data.hosted_targets ? `${data.hosted_targets.running ?? "checking…"} with running containers` : "not reported by this host")}${metric("Sandbox dev instances", String(instances.total), `${instances.running} running · ${instances.stopped} stopped`)}${metric("RAM used", host.memory_used_percent == null ? "unknown" : `${host.memory_used_percent}%`, `${number(host.memory_used_mb)} of ${number(host.memory_total_mb)} MiB`)}${metric("Load 1m", number(host.load_1m), "point-in-time host sample")}${metric("Disk used", `${diskPct.toFixed(1)}%`, `${bytes(host.disk_free_bytes)} free`)}</div>`;
  const moreMetrics = `<div class="grid grid-cols-2 gap-3 lg:grid-cols-4">${metric("Active jobs", number(data.jobs?.active), `${number(data.jobs?.queued)} queued`)}${metric("Containers", number(containers.length), data.containers?.status || "unavailable")}${metric("Storage breakdown", storage?.attribution_status || "unknown", storage?.status || "unavailable")}${metric("Unmatched containers", String(data.unattributed_containers?.length ?? "unknown"), "not confidently matched to an app or instance")}</div>`;
  const devTable = `<section><div class="mb-3 flex flex-wrap items-center justify-between gap-2"><h2 class="text-[14px] font-semibold">Sandbox dev instances on this host</h2><span class="text-[11px] ${theme.quiet}">made with <code>sb up</code> / <code>sb deploy</code>; hosted apps are listed above</span></div><div class="overflow-x-auto ${theme.panel}"><table class="w-full min-w-[520px] text-left"><thead><tr>${["Instance", "State", "RAM", CPU_LABEL, "Container match"].map(label => `<th class="p-3 ${theme.label}" ${label === CPU_LABEL ? `title="${esc(CPU_TITLE)}"` : ""}>${label}</th>`).join("")}</tr></thead><tbody>${instanceUsageRows.length ? instanceUsageRows.map(row => `<tr class="border-t border-neutral-200 dark:border-neutral-800"><td class="p-3 text-[12px] font-medium"><a data-link class="text-blue-700 hover:underline dark:text-blue-300" href="${remoteInstancePath(name, String(row.name))}">${esc(String(row.name))}</a></td><td class="p-3 text-[12px]">${row.running ? "running" : "stopped"}</td><td class="p-3 text-[12px] tabular-nums">${esc(bytes(row.memory_used_bytes))}</td><td class="p-3 text-[12px] tabular-nums">${esc(number(row.cpu_percent))}%</td><td class="p-3 text-[12px] ${theme.quiet}">${esc(String(row.attribution_status || "unattributed"))}</td></tr>`).join("") : `<tr><td colspan="5" class="p-4 text-[12px] ${theme.quiet}">No Sandbox dev instances on this host.</td></tr>`}</tbody></table></div></section>`;
  const processTables = `<div class="grid gap-4 xl:grid-cols-3">${table("Apps", apps, [["name", "App", row => String(row.name || "unknown")],["process_count", "Processes", row => number(row.process_count)],["rss_bytes", "RSS", row => bytes(row.rss_bytes)],["cpu_percent", "CPU avg", row => `${number(row.cpu_percent)}%`]], data.process_view?.status || "Process view unavailable")}${table("Processes", processes.slice(0, 50), [["pid", "PID", row => number(row.pid)],["name", "Name", row => String(row.name || "unknown")],["rss_bytes", "RSS", row => bytes(row.rss_bytes)],["cpu_percent", "CPU avg", row => `${number(row.cpu_percent)}%`]], "No process rows")}${table("Containers", containers, [["name", "Container", row => String(row.name || "unknown")],["memory_used_bytes", "Memory", row => bytes(row.memory_used_bytes)],["memory_percent", "Memory %", row => `${number(row.memory_percent)}%`],["cpu_percent", CPU_LABEL, row => `${number(row.cpu_percent)}%`]], data.containers?.status || "Container view unavailable")}</div>`;
  return `<div class="${theme.page}"><div class="${theme.shell} space-y-6">${header}${partial}${instanceDetail}${primaryMetrics}${hostedTargetsSection(name, data.hosted_targets)}${devTable}${disk}${storageSection}${fold("remote-more-measurements", "More measurements", "jobs, containers, matching", moreMetrics)}${fold("remote-processes", "Apps, processes and containers", `${apps.length} apps · ${processes.length} processes · ${containers.length} containers`, processTables)}</div></div>`;
}
