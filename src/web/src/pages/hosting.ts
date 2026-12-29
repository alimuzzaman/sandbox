// Hosted inventory and the diagnostics shared by hosted sites and stack pages.

import { esc } from "../dom";
import { store } from "../state";
import { theme } from "../theme";
import { hostingAnchor, hostingTargetPath } from "../router";
import { shareButtons } from "./share";
import { stackSignInAction } from "../ui/stack-signin";
import { morphChildren } from "../ui/morph";
import { toast } from "../ui/toast";
import type { HostedTargets, HostingApply, HostingHealth, HostingServer, HostingStack, HostingTarget, LifetimeRow, LifetimeView } from "../types";
import {
  applyLabel, cleanupDueCount, compareLifetimes, expiryTone, lifetimeLabel, reapLabel, timeLeft,
  CPU_LABEL, CPU_TITLE, MAIN_COPY_TITLE, READY_TO_CLEAN, type Tone,
} from "../ui/hostlabels";
import {
  endpointHasIssue, filterHostingEntries, hostingEntries, hostingStatus, HOSTING_SORTS,
  HOSTING_STATUSES, type HostingEntry, type HostingFilters,
} from "./hosting-records";

const when = (epoch: number | null | undefined): string =>
  epoch ? new Date(epoch * 1000).toLocaleString() : "unknown";
const short = (commit: string | null | undefined): string => commit ? commit.slice(0, 12) : "unknown";
const shortDate = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const shortDateWithYear = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });

const ICONS = {
  stack: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 12 9 5 9-5M3 16l9 5 9-5"/>',
  site: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 10h18m-14-2h.01m3 0h.01"/>',
  branch: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="6" r="2"/><path d="M6 7v10m12-9a8 8 0 0 1-10 8"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
} as const;

function icon(name: keyof typeof ICONS): string {
  return `<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${ICONS[name]}</svg>`;
}

function timestamp(epoch: number | null | undefined, compact = false): string {
  if (!epoch) return '<span class="hosting-muted">Unknown</span>';
  const date = new Date(epoch * 1000);
  if (!Number.isFinite(date.getTime())) return '<span class="hosting-muted">Unknown</span>';
  const full = when(epoch);
  const format = date.getFullYear() === new Date().getFullYear() ? shortDate : shortDateWithYear;
  return `<time datetime="${date.toISOString()}" title="${esc(full)}">${esc(compact ? format.format(date) : full)}</time>`;
}

function httpLink(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return (url.protocol === "https:" || url.protocol === "http:") && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

const HEALTH: Record<HostingHealth["status"], [string, string]> = {
  checking: ["checking…", "bg-neutral-100 text-neutral-600 dark:bg-neutral-800 dark:text-neutral-300"],
  up: ["up", "bg-emerald-50 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"],
  up_login: ["up (login required)", "bg-emerald-50 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"],
  redirect: ["redirects", "bg-blue-50 text-blue-800 dark:bg-blue-950 dark:text-blue-200"],
  client_error: ["client error", "bg-amber-50 text-amber-900 dark:bg-amber-950 dark:text-amber-100"],
  server_error: ["server error", "bg-rose-50 text-rose-800 dark:bg-rose-950 dark:text-rose-200"],
  unreachable: ["unreachable", "bg-rose-50 text-rose-800 dark:bg-rose-950 dark:text-rose-200"],
  not_checked: ["not checked", "bg-neutral-100 text-neutral-500 dark:bg-neutral-800 dark:text-neutral-400"],
};

const STATE: Record<HostingServer["state"], string> = {
  serving: "serving", redirecting: "redirecting", applying: "applying", failed: "last apply failed",
  instance_not_found: "instance not found", unknown: "unknown",
};

const ORIGIN: Record<HostingServer["origin"], string> = {
  route: "route", linked: "WordPress · linked", matched_by_name: "WordPress · matched by name",
};

const TONE_TEXT: Record<Tone, string> = {
  good: "text-emerald-700 dark:text-emerald-300",
  warn: "text-amber-700 dark:text-amber-300",
  bad: "text-rose-700 dark:text-rose-300",
  quiet: "text-neutral-500 dark:text-neutral-400",
};
const TONE_BADGE: Record<Tone, string> = {
  good: "bg-emerald-50 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200",
  warn: "bg-amber-50 text-amber-900 dark:bg-amber-950 dark:text-amber-100",
  bad: "bg-rose-50 text-rose-800 dark:bg-rose-950 dark:text-rose-200",
  quiet: "bg-neutral-100 text-neutral-600 dark:bg-neutral-800 dark:text-neutral-300",
};
const nowSeconds = (): number => Math.floor(Date.now() / 1000);

function badge(text: string, cls: string, title = ""): string {
  return `<span ${title ? `title="${esc(title)}"` : ""} class="inline-flex items-center whitespace-nowrap rounded-md px-2 py-0.5 text-[11px] font-medium ${cls}">${esc(text)}</span>`;
}

function healthBadge(health: HostingHealth): string {
  const [label, cls] = HEALTH[health.status] || HEALTH.not_checked;
  const detail = health.http_status ? `HTTP ${health.http_status}` : "";
  const checked = health.checked_at ? `checked ${when(health.checked_at)}` : "";
  return badge(detail && health.status !== "up" ? `${label} · ${detail}` : label, cls,
    [detail, checked].filter(Boolean).join(" · "));
}

function hostCell(row: HostingServer): string {
  const url = httpLink(row.url);
  const name = url
    ? `<a class="hosting-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(row.hostname)}</a>`
    : `<span class="font-medium">${esc(row.hostname)}</span>`;
  const notes = [row.primary ? "primary" : "", row.mode === "redirect" && row.target ? `redirects to ${row.target}` : "",
    row.hostname.startsWith("*.") ? "wildcard" : "", ORIGIN[row.origin],
    row.instance ? `instance ${row.instance}` : ""].filter(Boolean).join(" · ");
  return `${name}${notes ? `<div class="hosting-meta">${esc(notes)}</div>` : ""}`;
}

function refCell(row: HostingServer, revision?: HostingStack["page_access"]): string {
  if (row.origin === "route" && revision && revision.revision_status !== "verified")
    return `<span class="${theme.quiet}">${revision.revision_status === "not_delivered" ? "not delivered" : "unverified"}</span>`;
  if (!row.ref.branch && !row.ref.commit) return `<span class="${theme.quiet}">unknown</span>`;
  return `<span title="${esc(row.ref.commit || "")}">${row.ref.branch ? `${esc(row.ref.branch)} · ` : ""}<code class="text-[11px]">${esc(short(row.ref.commit))}</code></span>`;
}

function serversList(rows: HostingServer[], empty: string, revision?: HostingStack["page_access"]): string {
  if (!rows.length) return `<p class="hosting-muted">${esc(empty)}</p>`;
  return `<ul class="hosting-endpoints" role="list">${rows.map(row => `<li>
    <div>${hostCell(row)}</div>
    <div class="hosting-endpoint-health">${healthBadge(row.health)}</div>
    <div class="hosting-meta">State <span>${esc(STATE[row.state] || row.state)}</span></div>
    <div class="hosting-meta">Built from <span>${refCell(row, revision)}</span></div>
    ${row.health.checked_at ? `<div class="hosting-meta">Last checked ${timestamp(row.health.checked_at)}</div>` : ""}
  </li>`).join("")}</ul>`;
}

function applyLine(apply: HostingApply | null, commit: string | null = null): string {
  if (!apply) {
    const label = applyLabel(null, null, false);
    return `<span class="${TONE_TEXT[label.tone]}">${esc(label.text)}</span>${commit
      ? `<div class="mt-0.5 text-[11px] ${theme.quiet}">commit <code title="${esc(commit)}">${esc(short(commit))}</code></div>` : ""}`;
  }
  const label = applyLabel(apply.status, apply.reason, true);
  const time = apply.finished_at || apply.started_at;
  return `<span class="font-semibold ${TONE_TEXT[label.tone]}">${esc(label.text)}</span>
    <span class="${theme.quiet}"> · ${esc(when(time))}</span>${apply.request_id
      ? `<div class="mt-0.5 text-[11px] ${theme.quiet}">request <code>${esc(apply.request_id)}</code></div>` : ""}`;
}

// ---- lifetimes (spec 077, read-only) ----

function lifetimeBadge(view: LifetimeView | undefined): string {
  const tone: Tone = !view || view.classification !== "recorded" ? "quiet"
    : view.lifetime === "temporary" ? expiryTone(view, nowSeconds()) === "quiet" ? "warn" : expiryTone(view, nowSeconds())
    : "good";
  const title = view?.classification === "unclassified"
    ? (view.reason === "invalid" ? "The lifetime record could not be read or is invalid; server cleanup never removes it."
      : "No lifetime record; server cleanup never removes it.")
    : view?.classification === "unknown" ? "This source's lifetime records could not be read yet."
    : view?.canonical ? MAIN_COPY_TITLE : "";
  return badge(lifetimeLabel(view), TONE_BADGE[tone], title);
}

function expiryCell(view: LifetimeView | undefined): string {
  if (!view || view.classification !== "recorded" || view.expires_at == null)
    return `<span class="${theme.quiet}">—</span>`;
  const tone = expiryTone(view, nowSeconds());
  return `<span title="${esc(when(view.expires_at))}" class="${TONE_TEXT[tone]}">${esc(timeLeft(view.expires_at, nowSeconds()))}</span>
    <div class="mt-0.5 text-[11px] ${theme.quiet}">${esc(when(view.expires_at))}</div>`;
}

function reapCell(view: LifetimeView | undefined): string {
  const text = reapLabel(view);
  return text.startsWith(READY_TO_CLEAN)
    ? badge(text, TONE_BADGE.bad, "The server removes this copy on its next cleanup pass (reap-eligible).")
    : `<span class="${theme.quiet}">${esc(text)}</span>`;
}

function lifetimeLine(view: LifetimeView): string {
  const parts = [view.owner ? `owner ${view.owner}` : "", view.state && view.state !== "active" ? view.state : "",
    view.extended_count ? `extended ${view.extended_count}×` : ""].filter(Boolean).join(" · ");
  const left = view.classification === "recorded" && view.expires_at != null
    ? ` <span class="${TONE_TEXT[expiryTone(view, nowSeconds())]}">${esc(timeLeft(view.expires_at, nowSeconds()))}</span>` : "";
  return `<div class="mt-1.5 flex flex-wrap items-center gap-1.5 sm:justify-end">${lifetimeBadge(view)}${left}${
    view.reap_eligible && view.classification === "recorded" ? reapCell(view) : ""}</div>${parts
    ? `<div class="mt-0.5 text-[11px] ${theme.quiet}">${esc(parts)}</div>` : ""}`;
}

function lifetimesSection(rows: LifetimeRow[]): string {
  if (!rows.length) return "";
  const body = rows.map(row => {
    const path = hostingTargetPath(row.source === "this-server" ? "this-server" : row.remote, row.project, row.environment);
    const name = row.card
      ? `<a data-link href="${esc(path)}" class="hosting-link">${esc(row.name)}</a>`
      : `<span class="font-medium">${esc(row.name)}</span>`;
    const sub = [row.ref_branch || "", row.source === "this-server" ? "" : row.remote, row.card ? "" : "No active app"]
      .filter(Boolean).join(" · ");
    return `<tr class="border-t border-neutral-200 align-top dark:border-neutral-800">
      <td class="break-words p-3 text-[12px]">${name}${sub ? `<div class="mt-0.5 text-[11px] ${theme.quiet}">${esc(sub)}</div>` : ""}</td>
      <td class="break-words p-3 text-[12px]">${row.owner ? esc(row.owner) : `<span class="${theme.quiet}">—</span>`}</td>
      <td class="p-3 text-[12px]">${lifetimeBadge(row)}</td>
      <td class="p-3 text-[12px]">${expiryCell(row)}</td>
      <td class="p-3 text-[12px]">${reapCell(row)}</td>
      <td class="p-3 text-[12px]">${row.state ? esc(row.state) : `<span class="${theme.quiet}">—</span>`}</td>
      <td class="p-3 text-[12px] tabular-nums">${row.classification === "recorded" ? esc(String(row.extended_count)) : `<span class="${theme.quiet}">—</span>`}</td></tr>`;
  }).join("");
  // Secondary to the stacks themselves: collapsed, with a count of copies due for cleanup.
  const due = cleanupDueCount(rows);
  const dueBadge = due ? badge(`${due} ready to clean up`, TONE_BADGE.bad) : "";
  return `<details id="hosting-lifetimes" class="group space-y-3"><summary class="flex cursor-pointer list-none flex-wrap items-center gap-2 rounded-lg py-1 focus:outline-none focus:ring-2 focus:ring-blue-500">
    <svg aria-hidden="true" class="h-4 w-4 shrink-0 text-neutral-400 transition-transform group-open:rotate-90" viewBox="0 0 24 24" fill="none"><path d="m9 6 6 6-6 6" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
    <h2 class="text-[14px] font-semibold">Lifetimes</h2>${badge(`${rows.length} cop${rows.length === 1 ? "y" : "ies"}`, TONE_BADGE.quiet)}${dueBadge}
    <span class="ml-auto text-[11px] ${theme.quiet}">temporary copies nearest expiry first · read-only; cleanup runs on the server</span></summary>
    <div class="overflow-x-auto ${theme.panel}"><table class="w-full min-w-[760px] text-left"><thead><tr>${
      ["Copy", "Owner", "Lifetime", "Expires", "Cleanup", "State", "Extended"]
        .map(label => `<th scope="col" class="p-3 ${theme.label}">${label}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table></div></details>`;
}

function field(label: string, value: string): string {
  return `<div><dt>${esc(label)}</dt><dd>${value}</dd></div>`;
}

function sourceNote(source: string, remote: string): string {
  if (source !== "this-server") return `controller record · ${remote}`;
  return remote === "this-server" ? "this server" : `this server · recorded as ${remote}`;
}

function cardAnchor(row: { source: string; remote: string; project: string; environment: string }): string {
  return hostingAnchor(row.source === "this-server" ? "this-server" : row.remote, row.project, row.environment);
}

const usageBytes = (value: number): string => {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let n = Math.max(0, value), unit = 0;
  while (n >= 1024 && unit < units.length - 1) { n /= 1024; unit++; }
  return `${n.toFixed(unit > 1 ? 1 : 0)} ${units[unit]}`;
};

// Hosted targets on one host, with the containers attributed to each, for the
// host pages. `remote` is the inventory's name ("this-server" on a server).
// `hosted` is undefined when that host's inventory predates hosted targets.
export function hostedTargetsSection(remote: string, hosted: HostedTargets | undefined, loading = false): string {
  const head = `<div class="mb-3 flex items-center justify-between gap-3"><h2 class="text-[14px] font-semibold">Hosted apps (sb host apply / stacks)</h2><span class="text-[11px] ${theme.quiet}">separate from Sandbox dev instances · read-only</span></div>`;
  if (!hosted) {
    const text = loading ? "Loading this host's inventory…" : "This host's inventory does not report hosted targets yet (its control service needs an update).";
    return `<section>${head}<div class="${theme.panel} p-4 text-[12px] ${theme.quiet}">${esc(text)}</div></section>`;
  }
  const sorted = [...hosted.rows].sort((a, b) => compareLifetimes(a.lifetime, b.lifetime) || a.key.localeCompare(b.key));
  const rows = sorted.map(row => {
    const apply = applyLabel(row.last_apply_status, row.last_apply_reason, row.recorded);
    const owner = row.lifetime?.owner ? `<div class="mt-0.5 text-[11px] ${theme.quiet}">${esc(row.lifetime.owner)}</div>` : "";
    return `<tr class="border-t border-neutral-200 align-top dark:border-neutral-800">
    <td class="p-3 text-[12px] font-medium"><a data-link class="text-blue-700 hover:underline dark:text-blue-300" href="${esc(hostingTargetPath(remote, row.project, row.environment))}">${esc(row.project)} <span class="font-normal ${theme.quiet}">· ${esc(row.environment)}</span></a></td>
    <td class="p-3 text-[12px]">${row.stack_slug ? esc(row.stack_slug) : `<span class="${theme.quiet}">—</span>`}</td>
    <td class="p-3 text-[12px]">${row.lifetime ? `${lifetimeBadge(row.lifetime)}${owner}` : `<span class="${theme.quiet}" title="This host's runtime predates lifetimes in its inventory.">not reported</span>`}</td>
    <td class="p-3 text-[12px]">${expiryCell(row.lifetime)}</td>
    <td class="p-3 text-[12px]">${row.running ? "running" : row.running === null ? `<span class="${theme.quiet}">checking…</span>` : `<span class="${theme.quiet}">no running containers</span>`}</td>
    <td class="p-3 text-[12px] tabular-nums">${esc(String(row.container_count))}</td>
    <td class="p-3 text-[12px] tabular-nums">${esc(usageBytes(row.memory_used_bytes))}</td>
    <td class="p-3 text-[12px] tabular-nums" title="${esc(CPU_TITLE)}">${esc(String(row.cpu_percent))}%</td>
    <td class="p-3 text-[12px] ${TONE_TEXT[apply.tone]}">${esc(apply.text)}</td></tr>`;
  }).join("");
  const body = rows || `<tr><td colspan="9" class="p-4 text-[12px] ${theme.quiet}">No hosted targets on this host.</td></tr>`;
  const labels: Array<[string, string]> = [["Target", ""], ["Stack", ""], ["Lifetime", ""], ["Expires", ""], ["State", ""],
    ["Containers", ""], ["RAM", ""], [CPU_LABEL, CPU_TITLE], ["Last apply", ""]];
  return `<section>${head}<div class="overflow-x-auto ${theme.panel}"><table class="w-full min-w-[880px] text-left"><thead><tr>${labels.map(([label, title]) => `<th scope="col" ${title ? `title="${esc(title)}"` : ""} class="p-3 ${theme.label}">${esc(label)}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table></div><p class="mt-2 text-[11px] ${theme.quiet}">${esc(CPU_TITLE)}</p></section>`;
}

const MAIL_UNAVAILABLE: Record<Extract<HostingStack["mail_access"], { status: "unavailable" }>["reason"], string> = {
  no_port: "No Mailpit port recorded.",
  not_same_server: "Inbox access is available only from the panel on the hosting server.",
  inventory_unavailable: "Managed inbox access records are unavailable.",
  inventory_partial: "Managed inbox access records are incomplete or unmanaged.",
  not_found: "No managed tailnet name matches this Mailpit port.",
  not_ready: "The matching name has missing, expired or changed proxy/certificate records.",
  ambiguous: "Multiple managed names match this Mailpit port.",
  shared_port: "More than one stack, hosted site or instance on this server claims this Mailpit port.",
  claims_unverified: "Some records on this server could not be read, so this declared Mailpit port cannot be confirmed as this site's own.",
};

function mailAccess(item: { mail_access?: HostingStack["mail_access"] }): string {
  const access = item.mail_access;
  if (!access) return `<span class="${theme.quiet}">Inbox access records unavailable.</span>`;
  const upstream = access.upstream ? `<code>${esc(access.upstream)}</code>` : "";
  if (access.status === "ready") {
    const url = httpLink(access.url);
    if (url?.startsWith("https:")) return `<a class="hosting-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open inbox</a>
      <div class="hosting-meta">Tailnet HTTPS · ${upstream}</div>`;
    return `${upstream}<div class="hosting-meta">Managed inbox address unavailable.</div>`;
  }
  return `${upstream}<div class="hosting-meta">${esc(MAIL_UNAVAILABLE[access.reason] || "Managed inbox access is unavailable.")}</div>`;
}

export function stackStatusBadge(status: ReturnType<typeof hostingStatus>): string {
  return `<span class="hosting-status" data-tone="${status.tone}"><span aria-hidden="true"></span>${esc(status.label)}</span>`;
}

function copyField(label: string, value: string): string {
  return `<div class="hosting-copy"><code>${esc(value)}</code><button type="button" class="hosting-button hosting-copy-button"
    data-hosting-copy="${esc(value)}" aria-label="Copy ${esc(label)}" title="Copy ${esc(label)}">${icon("copy")}</button></div>`;
}

function stackCommands(stack: HostingStack): string {
  // The route's "this-server" alias is not a registered CLI remote.
  if (stack.remote === "this-server" || stack.remote.trim() !== stack.remote || stack.slug.trim() !== stack.slug ||
      !/^[a-z0-9][a-z0-9_-]*$/.test(stack.remote) || !/^[a-z0-9][a-z0-9-]{0,62}$/.test(stack.slug))
    return '<p class="hosting-muted">A registered controller remote name is needed for stack commands.</p>';
  const selector = `--remote ${stack.remote} --name ${stack.slug}`;
  return `<p class="hosting-meta">Run from a controller where <code>${esc(stack.remote)}</code> is registered.</p>
    <dl class="hosting-fields hosting-fields--commands">
      ${field("Status", copyField("status command", `sb host status ${selector} --json`))}
      ${field("Service logs", copyField("service logs command", `sb host logs ${selector} --lines 100`))}
      ${field("Diagnosis", copyField("diagnosis command", `sb host diagnose ${selector} --json`))}
    </dl>`;
}

function applyTimeline(apply: HostingApply | null): string {
  if (!apply) return '<p class="hosting-muted">No apply record.</p>';
  const outcome = applyLabel(apply.status, apply.reason, true);
  const start = apply.started_at ? `<li data-tone="quiet"><span>Apply started</span>${timestamp(apply.started_at)}</li>` : "";
  const finish = apply.finished_at ? `<li data-tone="${outcome.tone}"><span>${esc(outcome.text)}</span>${timestamp(apply.finished_at)}</li>` : "";
  return `${start || finish ? `<ol class="hosting-timeline" role="list">${start}${finish}</ol>` : ""}
    ${!finish ? `<p class="hosting-meta">Recorded outcome <strong>${esc(outcome.text)}</strong></p>` : ""}
    ${apply.request_id ? `<p class="hosting-meta">Request <code>${esc(apply.request_id)}</code></p>` : ""}`;
}

function endpointIssues(rows: HostingServer[]): string {
  const issues = rows.filter(endpointHasIssue);
  if (!issues.length) return "";
  return `<div class="hosting-notice" data-tone="bad"><h3>Endpoint issues</h3>
    <ul role="list">${issues.map(row => `<li><strong>${esc(row.hostname)}</strong> ·
      ${esc([STATE[row.state], HEALTH[row.health.status]?.[0], row.health.http_status ? `HTTP ${row.health.http_status}` : ""]
        .filter(Boolean).join(" · "))}${row.health.checked_at ? ` <span class="hosting-meta">(checked ${timestamp(row.health.checked_at)})</span>` : ""}
    </li>`).join("")}</ul></div>`;
}

function deliveredRevision(stack: HostingStack): string {
  const evidence = stack.page_access?.revision_status;
  if (evidence === "not_delivered") return '<span class="hosting-muted">No revision delivered</span>';
  if (evidence === "unverified") return '<span class="hosting-muted">Delivery unverified</span>';
  if (!stack.commit) return '<span class="hosting-muted">Unknown</span>';
  return `<code title="${esc(stack.commit)}">${esc(short(stack.commit))}</code>${evidence ? "" : ` <span class="hosting-meta">· verification unavailable</span>`}`;
}

export function stackCard(stack: HostingStack, heading: "h2" | "h3" = "h2"): string {
  const otherPorts = Object.entries(stack.ports || {}).filter(([name]) => name !== "mailpit")
    .map(([name, port]) => `${name} ${port}`).join(", ");
  const branch = stack.ref_branch || stack.ref;
  const signIn = stack.page_access?.sign_in;
  const signInControl = signIn?.available ? stackSignInAction(stack)
    : signIn?.message ? `<p class="hosting-meta">WordPress admin · ${esc(signIn.message)}</p>` : "";
  return `<div id="${esc(cardAnchor(stack))}" class="hosting-stack-details">
    <dl class="hosting-fields hosting-facts">
      ${field("Branch / ref", branch ? copyField("branch or ref", branch) : '<span class="hosting-muted">Unknown</span>')}
      ${field("Host", esc(sourceNote(stack.source, stack.remote)))}
      ${field("Owner", esc(stack.lifetime?.owner || "Unrecorded"))}
      ${field("Lifetime", `${lifetimeBadge(stack.lifetime)}${stack.lifetime?.expires_at != null && stack.lifetime.classification === "recorded" ? ` ${expiryCell(stack.lifetime)}` : ""}`)}
    </dl>
    <div class="hosting-owner-actions">${shareButtons(stack.remote, stack.slug)}${signInControl}</div>
    <section class="hosting-inspector-section"><${heading}>Endpoints${stack.servers.length ? ` (${stack.servers.length})` : ""}</${heading}>
      ${serversList(stack.servers, "No endpoints recorded for this stack.", stack.page_access)}
      ${endpointIssues(stack.servers)}
    </section>
    <section class="hosting-inspector-section"><${heading}>Last apply</${heading}>${applyTimeline(stack.last_apply)}</section>
    <details class="hosting-disclosure"><summary>Configuration</summary><dl class="hosting-fields">
      ${field("Revision", deliveredRevision(stack))}
      ${field("Template", stack.template ? `<code>${esc(stack.template)}</code>` : '<span class="hosting-muted">Unknown</span>')}
      ${field("Mailpit", mailAccess(stack))}
      ${field("Created", `${timestamp(stack.created_at)}${stack.ttl_expires_at ? `<div class="hosting-meta">Recorded stack TTL ${timestamp(stack.ttl_expires_at)}</div>` : ""}`)}
      ${otherPorts || stack.loopback_port ? field("Ports", `${stack.loopback_port ? `app <code>127.0.0.1:${esc(stack.loopback_port)}</code>` : ""}${otherPorts ? `<div>${esc(otherPorts)}</div>` : ""}`) : ""}
      ${stack.lifetime ? field("Cleanup", reapCell(stack.lifetime)) : ""}
    </dl></details>
    <details class="hosting-disclosure"><summary>CLI diagnostics</summary>${stackCommands(stack)}</details>
  </div>`;
}

function targetRow(target: HostingTarget): string {
  return `<section id="${esc(cardAnchor(target))}" tabindex="-1" class="hosting-target-details">
    <header class="hosting-heading">
      <div><h2>${esc(target.project)} · ${esc(target.environment)}</h2>
      <p class="hosting-meta">${esc(sourceNote(target.source, target.remote))}${target.stack_slug ? ` · stack ${esc(target.stack_slug)}` : ""}${target.commit && target.recorded ? ` · <code title="${esc(target.commit)}">${esc(short(target.commit))}</code>` : ""}</p></div>
      <div>${applyLine(target.last_apply, target.recorded ? null : target.commit)}${target.lifetime ? lifetimeLine(target.lifetime) : ""}</div>
    </header>
    ${target.recorded ? serversList(target.servers, "No hostnames recorded.") : `<p class="hosting-muted">Hostnames and apply outcome are available after the next <code>sb host apply</code>.</p>`}
    ${target.recorded && target.mailpit_port ? `<dl class="hosting-fields">${field("Mailpit", mailAccess(target))}</dl>` : ""}
  </section>`;
}

const filters: HostingFilters = { query: "", status: "all", host: "", sort: "updated" };
let displayedEntries: HostingEntry[] = [];
let lastAnchor = "";

function currentAnchor(): string {
  try { return decodeURIComponent(location.hash.slice(1)); } catch { return ""; }
}

function setAnchor(entries: HostingEntry[]): string {
  const anchor = currentAnchor();
  if (anchor !== lastAnchor && entries.some(entry => entry.anchor === anchor)) {
    lastAnchor = anchor;
    if (!filterHostingEntries(entries, filters).some(entry => entry.anchor === anchor))
      Object.assign(filters, { query: "", status: "all", host: "" });
  }
  if (!anchor) lastAnchor = "";
  return anchor;
}

function entryCount(visible: number, total: number): string {
  const records = total === 1 ? "record" : "records";
  return visible === total ? `${total} ${records}` : `${visible} of ${total} ${records}`;
}

function directoryRows(entries: HostingEntry[], selectedPath: string | undefined, embedded: boolean, total: number): string {
  if (!entries.length) {
    const message = total ? "No stacks or hosted sites match these filters."
      : store.hostingError || store.hosting?.partial_reasons.length ? "No stacks or hosted sites in the records available to the panel."
      : "No stacks or hosted sites have been recorded.";
    return `<tr><td colspan="7" class="hosting-empty">${message}</td></tr>`;
  }
  return entries.map(entry => {
    const { record, path, anchor, status } = entry;
    const selected = path === selectedPath;
    const attrs = !embedded && "slug" in record ? ` id="${esc(anchor)}" tabindex="-1"` : "";
    const owner = record.lifetime?.owner;
    const expiry = entry.expires != null ? expiryCell(record.lifetime) : lifetimeBadge(record.lifetime);
    const label = [entry.name !== record.project ? record.project : "", record.environment, entry.kind].filter(Boolean).join(" · ");
    return `<tr data-key="${esc(path)}"${attrs}${selected ? ' data-selected="true"' : ""}>
      <th scope="row" class="hosting-name-cell"><div class="hosting-name">
        <span class="hosting-entry-icon">${icon(entry.kind === "Stack" ? "stack" : "site")}</span>
        <div><a data-link data-hosting-row-link href="${esc(path)}"${selected ? ' aria-current="page"' : ""}>${esc(entry.name)}</a>
        <div class="hosting-meta">${esc(label)}</div>
        <div class="hosting-meta hosting-compact-meta">${esc([entry.hostLabel, owner, entry.expires != null ? timeLeft(entry.expires, nowSeconds()) : ""].filter(Boolean).join(" · "))}</div></div>
      </div></th>
      <td class="hosting-secondary">${esc(entry.hostLabel)}</td>
      <td>${entry.branch ? `<span class="hosting-ref">${icon("branch")}<code>${esc(entry.branch)}</code></span>` : '<span class="hosting-muted">Unknown</span>'}</td>
      <td>${stackStatusBadge(status)}${status.detail ? `<div class="hosting-meta">${esc(status.detail)}</div>` : ""}</td>
      <td class="hosting-secondary">${owner ? esc(owner) : '<span class="hosting-muted">Unrecorded</span>'}</td>
      <td class="hosting-secondary">${expiry}</td>
      <td>${timestamp(entry.updated, true)}</td>
    </tr>`;
  }).join("");
}

function directoryTable(entries: HostingEntry[], selectedPath: string | undefined, embedded: boolean): string {
  const visible = filterHostingEntries(entries, filters);
  const hostNames = new Map(entries.map(entry => [entry.host, entry.hostLabel]));
  if (filters.host && !hostNames.has(filters.host))
    hostNames.set(filters.host, filters.host === "this-server" ? "This server" : filters.host);
  const hostOptions = [...hostNames.entries()].sort((a, b) => a[1].localeCompare(b[1]));
  const counts: Record<HostingFilters["status"], number> = { all: entries.length, ready: 0, updating: 0, attention: 0, other: 0 };
  for (const entry of entries) counts[entry.status.group]++;
  return `<div class="hosting-directory-controls" data-hosting-controls>
    <div class="hosting-status-filters" role="group" aria-label="Filter by status">${Object.entries(HOSTING_STATUSES).map(([value, label]) =>
      `<button type="button" class="hosting-filter" data-hosting-status="${value}" aria-pressed="${value === filters.status}">
        ${esc(label)} <span class="hosting-filter-count">${counts[value as HostingFilters["status"]]}</span>
      </button>`).join("")}</div>
    <div class="hosting-control-row">
      <label class="hosting-search">${icon("search")}<span class="sr-only">Search stacks and hosted sites</span>
        <input type="search" data-hosting-query placeholder="Search stacks and sites" value="${esc(filters.query)}"></label>
      <label class="hosting-select"><span>Host</span><select data-hosting-host>
        <option value="">All hosts</option>${hostOptions.map(([value, label]) => `<option value="${esc(value)}"${value === filters.host ? " selected" : ""}>${esc(label)}</option>`).join("")}
      </select></label>
      <label class="hosting-select"><span>Sort</span><select data-hosting-sort>${Object.entries(HOSTING_SORTS).map(([value, label]) =>
        `<option value="${value}"${value === filters.sort ? " selected" : ""}>${esc(label)}</option>`).join("")}
      </select></label>
      <span class="hosting-result-count" data-hosting-count role="status" aria-atomic="true">${entryCount(visible.length, entries.length)}</span>
    </div>
  </div>
  <div class="hosting-table-scroll" role="region" aria-label="Stacks and sites table" tabindex="0"><table class="hosting-table">
    <thead><tr><th scope="col">Stack / site</th><th scope="col" class="hosting-secondary">Host</th>
      <th scope="col">Branch / ref</th><th scope="col">Status</th><th scope="col" class="hosting-secondary">Owner</th>
      <th scope="col" class="hosting-secondary">Expiry / lifetime</th><th scope="col">Last apply</th></tr></thead>
    <tbody data-hosting-rows>${directoryRows(visible, selectedPath, embedded, entries.length)}</tbody>
  </table></div>`;
}

export function hostingEvidence(): string {
  const data = store.hosting;
  const warning = store.hostingError
    ? `<p class="hosting-notice" data-tone="bad" role="alert">${data ? "Refresh failed. Showing the last loaded records. " : ""}${esc(store.hostingError)}</p>` : "";
  const partial = data?.partial_reasons.length
    ? `<p class="hosting-notice" data-tone="warn" role="status">Inventory is incomplete. Some records may be missing. ${esc(data.partial_reasons.join(", "))}.</p>` : "";
  return warning + partial;
}

export function hostingView(selection?: { path: string; inspector: string }): string {
  const { hosting: data, hostingError: error } = store;
  const embedded = !!selection;
  const entries = data ? hostingEntries(data) : [];
  displayedEntries = entries;
  if (embedded) lastAnchor = "";
  const anchor = !embedded ? setAnchor(entries) : "";
  const target = anchor ? data?.targets.find(item => cardAnchor(item) === anchor) : undefined;
  const directory = `<section class="hosting-directory" data-hosting-directory${embedded ? ' data-hosting-embedded="true"' : ""}>
    <header class="hosting-heading">
      <div>${embedded ? '<h2>Stacks &amp; sites</h2>' : '<h1 id="hosting-directory-heading" tabindex="-1">Stacks &amp; sites</h1>'}
      ${data ? `<p class="hosting-meta">Inventory updated ${timestamp(data.generated_at)}</p>` : ""}</div>
      ${embedded ? "" : '<button type="button" class="hosting-button" data-page-action="refresh-hosting">Refresh</button>'}
    </header>
    ${embedded ? "" : hostingEvidence()}
    ${data ? directoryTable(entries, selection?.path, embedded) : error ? "" : '<p class="hosting-muted" role="status">Loading stacks and hosted sites…</p>'}
    ${target ? targetRow(target) : ""}
    ${!embedded ? lifetimesSection(data?.lifetimes || []) : ""}
  </section>`;
  const inspector = selection ? `<div class="hosting-inspector">${selection.inspector}</div>` : "";
  return `<div class="hosting-page"><div class="hosting-shell"><div class="hosting-layout${embedded ? " hosting-layout--inspected" : ""}">
    ${directory}${inspector}
  </div></div></div>`;
}

function syncDirectoryControls(): void {
  const controls = document.querySelector("[data-hosting-controls]");
  if (!controls) return;
  const query = controls.querySelector<HTMLInputElement>("[data-hosting-query]");
  const host = controls.querySelector<HTMLSelectElement>("[data-hosting-host]");
  const sort = controls.querySelector<HTMLSelectElement>("[data-hosting-sort]");
  if (query && query.value !== filters.query) query.value = filters.query;
  if (host && host.value !== filters.host) host.value = filters.host;
  if (sort && sort.value !== filters.sort) sort.value = filters.sort;
  controls.querySelectorAll<HTMLButtonElement>("[data-hosting-status]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.hostingStatus === filters.status));
  });
}

function updateDirectory(): void {
  const directory = document.querySelector<HTMLElement>("[data-hosting-directory]");
  const rows = directory?.querySelector("[data-hosting-rows]");
  if (!directory || !rows) return;
  const visible = filterHostingEntries(displayedEntries, filters);
  const embedded = directory.hasAttribute("data-hosting-embedded");
  const template = document.createElement("template");
  template.innerHTML = directoryRows(visible, embedded ? location.pathname : undefined, embedded, displayedEntries.length);
  morphChildren(rows, template.content);
  const count = directory.querySelector("[data-hosting-count]");
  if (count) count.textContent = entryCount(visible.length, displayedEntries.length);
  syncDirectoryControls();
}

async function copyHostingValue(button: HTMLButtonElement): Promise<void> {
  const value = button.dataset.hostingCopy;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    toast("Copied to clipboard.", "ok");
    return;
  } catch {
    const code = button.parentElement?.querySelector("code");
    const selection = window.getSelection();
    if (!code || !selection || !button.isConnected) return;
    const range = document.createRange();
    range.selectNodeContents(code);
    selection.removeAllRanges();
    selection.addRange(range);
    let copied = false;
    try { copied = document.execCommand("copy"); } catch { /* Leave the command selected. */ }
    if (copied) selection.removeAllRanges();
    toast(copied ? "Copied to clipboard." : "Text selected. Press Ctrl+C or Command+C to copy.", copied ? "ok" : "info");
  }
}

let initialized = false;
export function initHostingUI(): void {
  if (initialized) return;
  initialized = true;
  document.addEventListener("input", event => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement) || !input.matches("[data-hosting-query]")) return;
    filters.query = input.value;
    updateDirectory();
  });
  document.addEventListener("change", event => {
    const select = event.target;
    if (!(select instanceof HTMLSelectElement)) return;
    if (select.matches("[data-hosting-host]")) filters.host = select.value;
    else if (select.matches("[data-hosting-sort]") && Object.prototype.hasOwnProperty.call(HOSTING_SORTS, select.value))
      filters.sort = select.value as HostingFilters["sort"];
    else return;
    updateDirectory();
  });
  document.addEventListener("click", event => {
    if (!(event.target instanceof Element)) return;
    const button = event.target.closest<HTMLButtonElement>("[data-hosting-status], [data-hosting-copy]");
    if (button?.hasAttribute("data-hosting-copy")) void copyHostingValue(button);
    const status = button?.dataset.hostingStatus;
    if (status && Object.prototype.hasOwnProperty.call(HOSTING_STATUSES, status)) {
      filters.status = status as HostingFilters["status"];
      updateDirectory();
    }
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest<HTMLAnchorElement>(".hosting-page a[data-link]");
    if (!link) return;
    const href = link.getAttribute("href") || "";
    const previousPath = location.pathname;
    // The router replaces the detail panel synchronously. Focus the new
    // destination after its delegated click handler has run.
    window.setTimeout(() => {
      if (href.startsWith("/hosting#") && link.hash === location.hash) {
        syncDirectoryControls();
        const target = document.getElementById(currentAnchor());
        target?.focus();
      } else if (href.startsWith("/hosting/") && previousPath !== location.pathname) {
        document.getElementById("hosting-inspector-heading")?.focus({ preventScroll: true });
      } else if (link.hasAttribute("data-hosting-close") && location.pathname === "/hosting") {
        const links = [...document.querySelectorAll<HTMLAnchorElement>("[data-hosting-row-link]")];
        (links.find(candidate => candidate.getAttribute("href") === previousPath) ||
          document.getElementById("hosting-directory-heading"))?.focus();
      }
    });
  }, true);
  window.addEventListener("hashchange", syncDirectoryControls);
}

export function hostingStillChecking(): boolean {
  const data = store.hosting;
  if (!data) return false;
  return [...data.stacks, ...data.targets].some(item => item.servers.some(row => row.health.status === "checking"));
}
