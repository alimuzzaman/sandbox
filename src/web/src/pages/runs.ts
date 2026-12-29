import { cap, esc } from "../dom";
import { localHostName, otherRemotes } from "../state";
import { patchHtml } from "../ui/morph";
import { REQUEST_TIMEOUT_MS } from "../ui/poller";

type Timestamp = string | number | null;

interface Run {
  job_id: string;
  kind?: string | null;
  lifecycle_state: string;
  queue_reason?: string | null;
  accepted_at?: Timestamp;
  started_at?: Timestamp;
  finished_at?: Timestamp;
  exit_code?: number | null;
  host?: string | null;
  operation?: string | null;
  queue_position?: number | null;
  health?: string | null;
}

interface RunList { ok: true; host: string; jobs: Run[] }
interface RunDetail {
  ok: true;
  host: string;
  job: Run;
  output: { text: string; truncated: boolean; available?: boolean };
}
interface RunFailure { ok: false; code?: string }

type RequestKind = "list" | "detail";
interface RunsState {
  remote: string;
  jobId: string;
  list?: RunList;
  detail?: RunDetail;
  errors: Partial<Record<RequestKind, string>>;
  requests: Partial<Record<RequestKind, AbortController>>;
  updatedAt?: number;
  timer: number;
  copyNotice?: string;
  copyFallback?: string;
}

const LIMIT = 100;
const OUTPUT_LIMIT = 65_536;
const ACTIVE_INTERVAL = 5_000;
const IDLE_INTERVAL = 15_000;
const JOB_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const STATES = {
  all: null,
  running: ["running", "cancelling"],
  queued: ["accepted", "queued"],
  succeeded: ["succeeded"],
  failed: ["failed", "timed_out", "interrupted"],
  cancelled: ["cancelled"],
} satisfies Record<string, readonly string[] | null>;
type StateFilter = keyof typeof STATES;

const QUEUE_REASONS = new Map([
  ["workspace_busy", "Waiting for the workspace"],
  ["instance_busy", "Waiting for the instance"],
  ["workspace_or_capacity_busy", "Waiting for the workspace or a worker slot"],
  ["queue_order", "Waiting for an earlier run"],
  ["capacity_busy", "Waiting for a worker slot"],
  ["resource_floor", "Waiting for free memory or disk space"],
  ["sync_generation_pending", "Waiting for a source sync"],
  ["sync_generation_launching", "Starting a source sync"],
  ["sync_generation_launch_committed", "Source sync is starting"],
]);

const RUN_ERRORS = new Map([
  ["invalid_run_query", "The host or run ID is invalid."],
  ["remote_not_found", "This remote is no longer registered."],
  ["job_not_found", "This run could not be found."],
  ["runs_unavailable", "Could not read run history on this host."],
  ["remote_runs_unsupported", "This remote does not support the Runs reader."],
]);

const ICON = {
  refresh: '<path d="M20 7v5h-5M4 17v-5h5M5.5 8a7 7 0 0 1 11.6-2.9L20 8M4 16l2.9 2.9A7 7 0 0 0 18.5 16"/>',
  search: '<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4 4"/>',
  terminal: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m7 9 3 3-3 3m6 0h4"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
  arrow: '<path d="m9 6 6 6-6 6"/>',
};

const dateFormat = new Intl.DateTimeFormat(undefined, {
  year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});
const clockFormat = new Intl.DateTimeFormat(undefined, {
  hour: "numeric", minute: "2-digit", second: "2-digit",
});

let state: RunsState | undefined;
let filter: StateFilter = "all";
let query = "";
let initialized = false;

const label = (value: string): string => cap(value.replace(/[_-]+/g, " "));
const svg = (icon: keyof typeof ICON): string =>
  `<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${ICON[icon]}</svg>`;

function page(): HTMLElement | null {
  return location.pathname.replace(/\/+$/, "") === "/runs" ? document.getElementById("runs-page") : null;
}

function routeHref(remote: string, jobId = ""): string {
  const params = new URLSearchParams();
  if (remote) params.set("remote", remote);
  if (jobId) params.set("job_id", jobId);
  const search = params.toString();
  return search ? `/runs?${search}` : "/runs";
}

function routeState(): RunsState {
  const params = new URLSearchParams(location.search);
  return { remote: params.get("remote") || "", jobId: params.get("job_id") || "", timer: 0, errors: {}, requests: {} };
}

function selectRoute(remote: string, jobId = ""): void {
  const href = routeHref(remote, jobId);
  if (href === location.pathname + location.search) return;
  history.pushState(history.state, "", href);
  enterRuns();
}

function millis(value: Timestamp | undefined): number {
  if (typeof value === "number") return new Date(value < 1e12 ? value * 1000 : value).getTime();
  return value ? Date.parse(value) : NaN;
}

function timestamp(value: Timestamp | undefined): string {
  const time = millis(value);
  return Number.isFinite(time)
    ? `<time datetime="${new Date(time).toISOString()}">${esc(dateFormat.format(time))}</time>`
    : "—";
}

function duration(run: Run): string {
  const start = millis(run.started_at);
  const end = run.finished_at ? millis(run.finished_at) : isActive(run) ? Date.now() : NaN;
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "—";
  const seconds = Math.floor((end - start) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  return `${hours ? `${hours}h ` : ""}${hours || minutes ? `${minutes}m ` : ""}${seconds % 60}s`;
}

const isActive = (run: Run): boolean =>
  STATES.running.includes(run.lifecycle_state) || STATES.queued.includes(run.lifecycle_state);
const runTitle = (run: Run): string => run.operation || (run.kind ? label(run.kind) : "Run");

function queueReason(run: Run): string {
  if (!STATES.queued.includes(run.lifecycle_state)) return "";
  return [
    run.queue_position != null ? `#${run.queue_position} in queue` : "",
    run.queue_reason ? QUEUE_REASONS.get(run.queue_reason) || label(run.queue_reason) : "",
  ].filter(Boolean).join(" · ");
}

function healthNote(run: Run): string {
  const health = run.health;
  return health && !["active", "terminal", "unknown"].includes(health) ? label(health) : "";
}

function badge(run: Run): string {
  const status = run.lifecycle_state;
  const tone = STATES.failed.includes(status) ? "error" :
    STATES.queued.includes(status) ? "queue" :
    STATES.running.includes(status) ? "active" :
    status === "succeeded" ? "success" : "neutral";
  return `<span class="runs-badge runs-badge--${tone}">${esc(label(status || "Unknown"))}</span>`;
}

function row(run: Run, current: RunsState): string {
  const selected = run.job_id === current.jobId;
  const note = queueReason(run) || healthNote(run);
  return `<tr data-key="${esc(run.job_id)}" data-run-row="${esc(run.job_id)}" ${selected ? "data-selected" : ""}>
    <th scope="row">
      <a class="runs-job-link" data-run-link="${esc(run.job_id)}"
        href="${esc(routeHref(current.remote, run.job_id))}" ${selected ? 'aria-current="true"' : ""}>
        <span>${esc(runTitle(run))}</span>
        <code title="${esc(run.job_id)}">${esc(run.job_id)}</code>
      </a>
    </th>
    <td>${badge(run)}${note ? `<small class="runs-row-note" title="${esc(note)}">${esc(note)}</small>` : ""}</td>
    <td class="runs-host-cell">${esc(run.host || current.list?.host || current.remote || localHostName())}</td>
    <td class="runs-date-cell">${timestamp(run.accepted_at)}</td>
    <td class="runs-duration-cell">${duration(run)}</td>
    <td class="runs-row-arrow">${svg("arrow")}</td>
  </tr>`;
}

function fact(name: string, markup: string): string {
  return `<div><dt>${name}</dt><dd>${markup}</dd></div>`;
}

function inspector(current: RunsState, jobs: Run[]): string {
  const { jobId, detail, errors, copyNotice, copyFallback } = current;
  const run = detail?.job || jobs.find(item => item.job_id === jobId);
  const rawOutput = detail?.output.text || "";
  const truncated = detail?.output.truncated || rawOutput.length > OUTPUT_LIMIT;
  const error = errors.detail;
  const output = rawOutput.slice(-OUTPUT_LIMIT);
  const dates: [string, Timestamp | undefined][] = run ? [
    ["Accepted", run.accepted_at], ["Started", run.started_at], ["Finished", run.finished_at],
  ] : [];
  const timeline = dates.filter(([, time]) => Number.isFinite(millis(time)))
    .map(([name, time]) => fact(name, timestamp(time))).join("");
  const emptyOutput = error || detail?.output.available === false ? "Output unavailable." :
    detail ? "No retained output yet." : "Loading output…";
  return `<aside class="runs-inspector" id="runs-inspector" aria-labelledby="runs-inspector-title">
    <header class="runs-inspector-head">
      <span class="runs-inspector-icon">${svg("terminal")}</span>
      <div class="runs-inspector-title">
        <h2 id="runs-inspector-title">${esc(run ? runTitle(run) : "Run details")}</h2>
        <code>${esc(jobId)}</code>
      </div>
      ${run ? badge(run) : ""}
      <button type="button" class="runs-button runs-icon-button" data-runs-close aria-label="Close run details">${svg("close")}</button>
    </header>
    <div class="runs-inspector-body">
      <div class="runs-inspector-meta">
        ${run ? `<dl class="runs-facts">
          ${fact("Host", esc(run.host || detail?.host || current.list?.host || current.remote || localHostName()))}
          ${run.kind ? fact("Kind", esc(label(run.kind))) : ""}
          ${fact("Duration", duration(run))}
          ${run.exit_code != null ? fact("Exit code", esc(run.exit_code)) : ""}
          ${run.health ? fact("Health", esc(label(run.health))) : ""}
        </dl>
        ${queueReason(run) ? `<p class="runs-queue-note">${esc(queueReason(run))}</p>` : ""}
        ${timeline ? `<dl class="runs-timeline">${timeline}</dl>` : ""}` : ""}
        ${JOB_ID.test(jobId) ? `<div class="runs-copy-actions">
          <button type="button" class="runs-button" data-runs-copy="status">${svg("copy")} Copy status command</button>
          <button type="button" class="runs-button" data-runs-copy="output">${svg("copy")} Copy output command</button>
        </div>` : ""}
        <p class="runs-copy-notice" role="status">${esc(copyNotice || "")}</p>
        ${copyFallback ? `<input id="runs-copy-fallback" class="runs-input" aria-label="CLI command" readonly value="${esc(copyFallback)}">` : ""}
      </div>
      <div class="runs-terminal">
        <div class="runs-terminal-head">
          <h3 id="runs-output-title">Output</h3>
          ${truncated ? '<span>Truncated to the latest retained output</span>' : ""}
        </div>
        ${error ? `<p class="runs-output-error" role="status">${esc(error)}</p>` : ""}
        <pre id="runs-output" data-key="${esc(jobId)}" tabindex="0" aria-labelledby="runs-output-title"><code${output ? "" : ' class="runs-output-placeholder"'}>${esc(output || emptyOutput)}</code></pre>
      </div>
    </div>
  </aside>`;
}

function body(current: RunsState): string {
  const jobs = current.list?.jobs || [];
  const needle = query.trim().toLowerCase();
  const matching = jobs.filter(run => !needle || [
    run.job_id, runTitle(run), run.kind, run.host || current.list?.host, run.lifecycle_state, queueReason(run),
  ].some(value => value?.toLowerCase().includes(needle)));
  const matches = (run: Run, key: StateFilter): boolean => STATES[key]?.includes(run.lifecycle_state) ?? true;
  const visible = matching.filter(run => matches(run, filter));
  const hosts = otherRemotes().map(remote => remote.name);
  if (current.remote && !hosts.includes(current.remote)) hosts.unshift(current.remote);
  const error = current.errors.list;
  const live = error ? (current.list ? "Refresh failed" : "Unavailable") : current.list ? "Live" : "Connecting";
  const statusText = current.updatedAt ? `Updated ${clockFormat.format(current.updatedAt)}` : live;
  const empty = current.list
    ? jobs.length ? "No runs match these filters." : "No durable runs on this host."
    : error ? "Run history is unavailable." : "Loading runs…";
  return `<div class="runs-toolbar">
      <div class="runs-filters" role="group" aria-label="Filter runs by status">
        ${(Object.keys(STATES) as StateFilter[]).map(key => `<button type="button" class="runs-filter"
          data-runs-filter="${key}" aria-pressed="${key === filter}">${label(key)}
          ${current.list ? `<span>${matching.filter(run => matches(run, key)).length}</span>` : ""}</button>`).join("")}
      </div>
      <div class="runs-controls">
        <label class="runs-search">${svg("search")}
          <input id="runs-search" class="runs-input" type="search" aria-label="Search runs" placeholder="Search runs" value="${esc(query)}">
        </label>
        <select id="runs-host" class="runs-input" aria-label="Run host">
          <option value="">${localHostName()}</option>
          ${hosts.map(host => `<option value="${esc(host)}" ${host === current.remote ? "selected" : ""}>${esc(host)}</option>`).join("")}
        </select>
      </div>
    </div>
    ${error ? `<p class="runs-list-error" role="status">${esc(error)}${current.list ? " Showing the last successful refresh." : ""}</p>` : ""}
    <div class="runs-workbench${current.jobId ? " runs-has-selection" : ""}">
      <section class="runs-list" aria-label="Run history">
        <div id="runs-table-scroll" class="runs-table-scroll" tabindex="0" role="region" aria-label="Runs table">
          <table class="runs-table" aria-label="Recent durable runs">
            <thead><tr>
              <th scope="col">Operation</th><th scope="col">Status</th>
              <th scope="col" class="runs-host-cell">Host</th><th scope="col" class="runs-date-cell">Accepted</th>
              <th scope="col" class="runs-duration-cell">Duration</th><th scope="col" class="runs-row-arrow"><span class="runs-visually-hidden">Details</span></th>
            </tr></thead>
            <tbody>${visible.length ? visible.map(run => row(run, current)).join("")
              : `<tr><td class="runs-empty" colspan="6">${empty}</td></tr>`}</tbody>
          </table>
        </div>
        <div class="runs-list-footer">
          <span>${current.list ? `${visible.length} of ${jobs.length} recent runs` : ""}</span>
          <span class="runs-live" data-live-state="${error ? "error" : current.list ? "live" : "waiting"}">
            <span role="status">${live}</span>${statusText === live ? "" : `<span>${esc(statusText)}</span>`}
          </span>
        </div>
      </section>
      ${current.jobId ? inspector(current, jobs) : ""}
    </div>`;
}

export function runsView(): string {
  const route = routeState();
  const current = state && state.remote === route.remote && state.jobId === route.jobId ? state : route;
  return `<section id="runs-page" class="runs-page" aria-labelledby="runs-title">
    <header class="runs-heading">
      <div><h1 id="runs-title">Runs</h1><p>Track durable jobs and inspect their retained output.</p></div>
      <button type="button" class="runs-button runs-refresh" data-runs-refresh>${svg("refresh")} Refresh</button>
    </header>
    <div id="runs-body" data-morph-preserve>${body(current)}</div>
  </section>`;
}

function paint(current: RunsState): void {
  const root = page();
  const content = root?.querySelector("#runs-body");
  if (state !== current || !content) return;
  const table = content.querySelector<HTMLElement>("#runs-table-scroll");
  const tableTop = table?.scrollTop ?? 0;
  const tableLeft = table?.scrollLeft ?? 0;
  const pre = content.querySelector<HTMLElement>("#runs-output");
  const sameOutput = pre?.dataset.key === current.jobId;
  const outputTop = pre?.scrollTop ?? 0;
  const outputLeft = pre?.scrollLeft ?? 0;
  const followOutput = !pre || !sameOutput || pre.scrollHeight - pre.clientHeight - outputTop <= 4;
  const focused = document.activeElement as HTMLElement | null;
  const focusedJob = focused?.dataset.runLink;
  if (!patchHtml(content, body(current))) return;
  content.querySelector<HTMLElement>("#runs-table-scroll")?.scrollTo(tableLeft, tableTop);
  const output = content.querySelector<HTMLElement>("#runs-output");
  output?.scrollTo(sameOutput ? outputLeft : 0, followOutput ? output.scrollHeight : outputTop);
  const host = content.querySelector<HTMLSelectElement>("#runs-host");
  if (host && host.value !== current.remote) host.value = current.remote;
  if (focusedJob && !focused?.isConnected) {
    [...content.querySelectorAll<HTMLAnchorElement>("[data-run-link]")]
      .find(link => link.dataset.runLink === focusedJob)?.focus({ preventScroll: true });
  }
}

function stopRequest(current: RunsState, kind: RequestKind): void {
  const controller = current.requests[kind];
  delete current.requests[kind];
  controller?.abort();
}

function pause(current: RunsState): void {
  window.clearTimeout(current.timer);
  stopRequest(current, "list");
  stopRequest(current, "detail");
}

async function request(current: RunsState, kind: RequestKind): Promise<void> {
  if (current.requests[kind]) return;
  const jobId = current.jobId;
  if (kind === "detail" && !JOB_ID.test(jobId)) {
    current.errors.detail = "This run ID is invalid.";
    paint(current);
    return;
  }

  const params = new URLSearchParams();
  if (current.remote) params.set("remote", current.remote);
  if (kind === "list") params.set("limit", String(LIMIT));
  const path = kind === "list" ? "/api/runs" : `/api/runs/${encodeURIComponent(jobId)}`;
  const search = params.toString();
  const controller = new AbortController();
  current.requests[kind] = controller;
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  const ownsRequest = (): boolean =>
    state === current && !!page() && current.requests[kind] === controller;

  try {
    const response = await fetch(search ? `${path}?${search}` : path, {
      cache: "no-store", signal: controller.signal,
    });
    const data = await response.json().catch(() => null) as RunList | RunDetail | RunFailure | null;
    if (!ownsRequest()) return;
    if (!response.ok || data?.ok !== true) {
      const message = data?.ok === false && data.code ? RUN_ERRORS.get(data.code) : undefined;
      throw new Error(message || `Could not load ${kind === "list" ? "runs" : "run details"} (${response.status}).`);
    }
    if (kind === "list" && "jobs" in data && Array.isArray(data.jobs)) {
      current.list = data;
      current.updatedAt = Date.now();
    } else if (kind === "detail" && "job" in data && data.job?.job_id === jobId && typeof data.output?.text === "string") {
      current.detail = data;
    } else {
      throw new Error("The server returned an unexpected response.");
    }
    delete current.errors[kind];
  } catch (error) {
    if (ownsRequest()) {
      current.errors[kind] = controller.signal.aborted
        ? "The request timed out."
        : error instanceof Error ? error.message : "Could not reach the server.";
    }
  } finally {
    window.clearTimeout(timeout);
    if (ownsRequest()) {
      delete current.requests[kind];
      paint(current);
    }
  }
}

function refresh(current: RunsState, manual = false): void {
  if (state !== current || !page() || document.hidden) return;
  window.clearTimeout(current.timer);
  const requests = [request(current, "list")];
  if (current.jobId && (manual || !current.detail || isActive(current.detail.job) || current.errors.detail)) {
    requests.push(request(current, "detail"));
  }
  void Promise.all(requests).finally(() => {
    if (state !== current || !page() || document.hidden) return;
    const active = current.list?.jobs.some(isActive) || (current.detail && isActive(current.detail.job));
    window.clearTimeout(current.timer);
    current.timer = window.setTimeout(() => refresh(current), active ? ACTIVE_INTERVAL : IDLE_INTERVAL);
  });
}

export function enterRuns(): void {
  if (!page()) return;
  initRunsUI();
  const next = routeState();
  if (!state || state.remote !== next.remote) {
    if (state) pause(state);
    state = next;
    paint(state);
    refresh(state);
  } else if (state.jobId !== next.jobId) {
    stopRequest(state, "detail");
    state.jobId = next.jobId;
    delete state.detail;
    delete state.errors.detail;
    delete state.copyNotice;
    delete state.copyFallback;
    paint(state);
    if (next.jobId && !document.hidden) void request(state, "detail");
  } else {
    paint(state);
  }
}

function shellWord(text: string): string {
  return /^[A-Za-z0-9_][A-Za-z0-9_.:-]*$/.test(text) ? text : "'" + text.replace(/'/g, "'\\''") + "'";
}

async function copyCommand(current: RunsState, kind: "status" | "output"): Promise<void> {
  const { jobId, remote } = current;
  if (!JOB_ID.test(jobId)) return;
  const target = remote ? ` --remote=${shellWord(remote)}` : " --local";
  const command = `sb job-${kind} ${shellWord(jobId)}${target}${kind === "status" ? " --json" : " --tail-bytes 8192"}`;
  let copied = false;
  try {
    await navigator.clipboard.writeText(command);
    copied = true;
  } catch {
    // An HTTP panel may lack clipboard access. Offer the command as selectable text.
  }
  if (state !== current || !page() || current.jobId !== jobId) return;
  current.copyNotice = copied ? `Copied ${kind} command.` : "Select and copy the CLI command.";
  current.copyFallback = copied ? undefined : command;
  paint(current);
  if (!copied) {
    const input = document.querySelector<HTMLInputElement>("#runs-copy-fallback");
    input?.focus({ preventScroll: true });
    input?.select();
  }
}

export function initRunsUI(): void {
  if (initialized) return;
  initialized = true;
  const outlet = document.getElementById("detail");
  if (outlet) {
    new MutationObserver(() => {
      if (state && !page()) {
        pause(state);
        state = undefined;
      }
    }).observe(outlet, { childList: true });
  }

  document.addEventListener("visibilitychange", () => {
    if (!state || !page()) return;
    if (document.hidden) pause(state);
    else refresh(state, true);
  });
  window.addEventListener("pagehide", () => { if (state) pause(state); });
  window.addEventListener("pageshow", event => { if (event.persisted && state) refresh(state, true); });

  document.addEventListener("input", event => {
    const input = event.target;
    if (!state || !page() || !(input instanceof HTMLInputElement) || input.id !== "runs-search") return;
    query = input.value;
    paint(state);
  });

  document.addEventListener("change", event => {
    const select = event.target;
    if (!state || !page() || !(select instanceof HTMLSelectElement) || select.id !== "runs-host") return;
    selectRoute(select.value);
  });

  document.addEventListener("click", event => {
    const target = event.target instanceof Element ? event.target : null;
    const root = page();
    if (!state || !target || !root?.contains(target) || event.defaultPrevented || event.button !== 0) return;
    if (target.closest("[data-runs-refresh]")) {
      refresh(state, true);
    } else if (target.closest("[data-runs-close]")) {
      const jobId = state.jobId;
      selectRoute(state.remote);
      const link = [...root.querySelectorAll<HTMLAnchorElement>("[data-run-link]")]
        .find(item => item.dataset.runLink === jobId);
      (link || root.querySelector<HTMLButtonElement>("[data-runs-refresh]"))?.focus({ preventScroll: true });
    } else {
      const status = target.closest<HTMLElement>("[data-runs-filter]")?.dataset.runsFilter;
      const command = target.closest<HTMLElement>("[data-runs-copy]")?.dataset.runsCopy;
      const rowId = target.closest<HTMLElement>("[data-run-row]")?.dataset.runRow;
      if (status && Object.prototype.hasOwnProperty.call(STATES, status)) {
        filter = status as StateFilter;
        paint(state);
      } else if (command === "status" || command === "output") {
        void copyCommand(state, command);
      } else if (rowId && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
        event.preventDefault();
        selectRoute(state.remote, rowId);
      }
    }
  });
}
