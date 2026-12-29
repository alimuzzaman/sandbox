// Entry point: wire dashboard controls, initialise the router, and start
// the single-flight refresh scheduler.

import { $ } from "./dom";
import { store, thisServer } from "./state";
import { fetchData, fetchRemotes, fetchUsage, fetchRemote, fetchHosting } from "./api";
import { navigate, initRouter, onRoute, currentRoute, isHostingRoute, hostContext, instancePath } from "./router";
import { render, renderSidebar, renderDetail, activeInstanceName } from "./render";
import { initModal, modal } from "./ui/modal";
import { initNavigation } from "./ui/navigation";
import { initCsel } from "./ui/csel";
import { initRowMenu } from "./ui/rowmenu";
import {
  initConsole, setConsoleRefresh, setConsoleRepaint, consoleClose, openTerminal,
} from "./ui/console";
import { toast } from "./ui/toast";
import {
  act, op, copyText, loadUsageThenRender, runInstanceAction, setActionDeps,
} from "./actions";
import { doCreate, initCreateForm } from "./pages/create";
import { initInstanceUI } from "./pages/instance";
import { hostingStillChecking, initHostingUI } from "./pages/hosting";
import { recordHostInventory } from "./pages/remote";
import { initHostsUI } from "./pages/hosts";
import { initRunsUI, enterRuns } from "./pages/runs";
import { initWorkspace } from "./ui/workspace";
import { initShareUI } from "./pages/share";
import { openCleanup } from "./pages/cleanup";
import { initStackSignIn } from "./ui/stack-signin";
import { remoteBusyVisible, routeLoads } from "./ui/refresh-policy";
import type { Route } from "./router";

// ---- data refresh scheduler ----
// Network inventory can take tens of seconds. A recursive scheduler plus one
// shared promise ensures a slow request can never be overlapped by the next
// tick, a route change, or a visibility event.
let refreshInFlight: Promise<void> | null = null;
let refreshQueued = false;
const remoteInFlight = new Map<string, Promise<void>>();

// `foreground` marks a refresh the user asked for. A background poll of a host
// already on screen stays quiet: no busy flag, no disabled buttons, no redraw
// until its answer differs from what is shown.
function loadRemote(name: string, mode: "fast" | "deep" = "fast", foreground = false): Promise<void> {
  const active = remoteInFlight.get(name);
  if (active && mode === "fast") {
    if (foreground && !store.remoteBusy[name]) {
      store.remoteBusy[name] = true;
      renderSidebar(false);
      renderDetail(false);
      active.catch(() => undefined).then(() => { delete store.remoteBusy[name]; renderSidebar(false); renderDetail(false); });
    }
    return active;
  }
  const run = async (): Promise<void> => {
    if (active) await active;
    const showBusy = remoteBusyVisible(foreground, !!store.remote[name]);
    if (showBusy) {
      store.remoteBusy[name] = true;
      renderSidebar(false);
      renderDetail(false);
    }
    try {
      store.remote[name] = recordHostInventory(name, await fetchRemote(name, mode));
    } finally {
      if (showBusy) delete store.remoteBusy[name];
      renderSidebar(false);
    }
  };
  const request = run().finally(() => {
    if (remoteInFlight.get(name) === request) remoteInFlight.delete(name);
  });
  remoteInFlight.set(name, request);
  return request;
}

// Stacks and hosted sites: one request at a time. While health checks are
// still running on the server, look again a few times, then fall back to the
// normal poll.
let hostingInFlight: Promise<void> | null = null;
let hostingFollowUps = 0;
let hostingTimer = 0;
function loadHosting(): Promise<void> {
  if (hostingInFlight) return hostingInFlight;
  hostingInFlight = (async () => {
    try {
      store.hosting = await fetchHosting();
      store.hostingError = null;
    } catch (error) {
      store.hostingError = error instanceof Error ? error.message : "Hosting view unavailable";
    } finally {
      hostingInFlight = null;
      renderDetail(false);
      scrollToHostingAnchor();
    }
    window.clearTimeout(hostingTimer);
    if (isHostingRoute() && hostingStillChecking() && hostingFollowUps < 3) {
      hostingFollowUps++;
      hostingTimer = window.setTimeout(() => { void loadHosting(); }, 5000);
    }
  })();
  return hostingInFlight;
}
function refreshHosting(): void { hostingFollowUps = 0; scrolledHash = ""; void loadHosting(); }

// A host page links to one card as /hosting#<anchor>; scroll to it once per visit.
let scrolledHash = "";
function scrollToHostingAnchor(): void {
  if (currentRoute().page !== "hosting" || !location.hash || location.hash === scrolledHash) return;
  let id = "";
  try { id = decodeURIComponent(location.hash.slice(1)); } catch { return; }
  const card = document.getElementById(id);
  if (!card) return;
  scrolledHash = location.hash;
  card.scrollIntoView({ block: "start" });
}

async function performRefresh(): Promise<void> {
  if (store.paused) return;
  store.sync.refreshing = true;
  // The previous error stays on screen until this refresh settles, so a
  // persistent failure does not blink off and on with every poll.
  let error: string | null = null;
  // The hosting view reads local files only; never hold it behind the slower
  // instance inventory.
  if (isHostingRoute()) void loadHosting();
  try {
    // Remote summaries are registry-local and cheap; local instance rows may
    // require one Compose probe per registered project. Fetch them separately
    // so the remote rail can render while the slower local inventory finishes.
    let remoteSummariesLoaded = false;
    const remoteSummaries = fetchRemotes().then(({ remotes }) => {
      remoteSummariesLoaded = true;
      store.data = { ...store.data, remotes };
      renderSidebar(false);
      renderDetail(false);
    });
    const localData = fetchData().then(data => {
      store.data = {
        ...data,
        remotes: remoteSummariesLoaded ? store.data.remotes : data.remotes,
      };
      store.localLoaded = true;
      renderSidebar(false);
      renderDetail(false);
    });
    const results = await Promise.allSettled([remoteSummaries, localData]);
    const failures = results.filter(
      (result): result is PromiseRejectedResult => result.status === "rejected",
    );
    if (failures.length === results.length) throw failures[0].reason;
    if (failures.length) {
      const failure = failures[0].reason;
      error = failure instanceof Error ? failure.message : "Refresh incomplete";
    }
    const route = currentRoute();
    if (route.page === "remote" || route.page === "storage" || route.page === "remote-instance") {
      await loadRemote(route.name);
    } else if (thisServer()) {
      // On a Sandbox server, /host/local lists the server's hosted apps and the
      // sidebar counts them, so its own inventory loads on every other page too.
      await loadRemote(thisServer()!.name);
    }
    store.sync.lastCompleted = Date.now();
  } catch (failure) {
    error = failure instanceof Error ? failure.message : "Refresh failed";
  } finally {
    store.sync.error = error;
    store.sync.refreshing = false;
    store.localLoaded = true;
    renderSidebar();
    renderDetail(false);
  }
}

function refresh(queueAfterCurrent = false): Promise<void> {
  if (refreshInFlight) {
    if (queueAfterCurrent) refreshQueued = true;
    return refreshInFlight;
  }
  refreshInFlight = performRefresh().finally(() => {
    refreshInFlight = null;
    if (refreshQueued) {
      refreshQueued = false;
      void refresh();
    }
  });
  return refreshInFlight;
}

// ---- page-level handlers ----
// Usage loads whenever /usage is reached: sidebar link, typed URL, back/forward.
let usageInFlight: Promise<void> | null = null;
function loadUsage(): Promise<void> {
  if (usageInFlight) return usageInFlight;
  store.usageLoading = true;
  renderDetail(false);
  usageInFlight = (async () => {
    try { store.usage = await fetchUsage(); } catch { store.usage = { available: false }; }
    finally {
      store.usageLoading = false;
      usageInFlight = null;
      renderDetail(false);
    }
  })();
  return usageInFlight;
}

function showUsage(): void { navigate("/usage"); }

function requireLocal(action: string): boolean {
  if (hostContext().kind === "local") return true;
  toast(`${action} is available only for the local host`, "err");
  return false;
}
async function refreshRemote(name: string, deep = false): Promise<void> {
  try {
    await loadRemote(name, deep ? "deep" : "fast", true);
    renderDetail(true);
    if (deep && store.remote[name]?.storage?.index_refresh?.running) {
      toast("Folder scan running on the server. It can take 20 minutes or more; you can leave this page.", "ok");
    }
  } catch {
    toast("remote inventory refresh failed", "err");
  }
}

async function refreshHosts(): Promise<void> {
  const names = store.data.remotes.filter(remote => remote.control_ready).map(remote => remote.name);
  const outcomes = await Promise.allSettled(names.map(name => loadRemote(name, "fast", true)));
  const failed = outcomes.filter(outcome => outcome.status === "rejected").length;
  if (failed) toast(`${failed} host ${failed === 1 ? "refresh" : "refreshes"} failed`, "err");
  renderDetail(true);
}

function showHelp(): void {
  modal({
    title: "How AI agents work here", okText: "Got it",
    desc: "The sandbox gives Codex, Claude, and other connected agents a live WordPress to act in, so they can verify " +
      "instead of guess: run WP-CLI, hit REST + the DB, open pages in a real " +
      "browser, read/edit your plugin's code, and tail logs. Say \"focus <plugin>\" " +
      "or \"work on <plugin>\" in chat — the agent picks the matching environment, " +
      "symlinks the plugin in, loads its code + context, and can build, reproduce, " +
      "and fix end-to-end. One MCP server (mcp__sandbox__*) serves every project — " +
      "each tool takes the project directory and resolves the right environment from " +
      "the registry. Open an environment on the left for its exact snippet. It's " +
      "real WordPress — break it freely, snapshot or delete anytime.",
  });
}

function initPageActions(detail: HTMLElement): void {
  detail.addEventListener("click", event => {
    if (!(event.target instanceof Element)) return;
    const button = event.target.closest<HTMLButtonElement>("button[data-page-action], button[data-copy-text]");
    if (!button || button.matches(":disabled")) return;
    const { pageAction, copyText: text, remote, scanMode } = button.dataset;
    if (text !== undefined) copyText(text, button);
    switch (pageAction) {
      case "new-instance": doCreate(); break;
      case "show-help": showHelp(); break;
      case "show-usage": showUsage(); break;
      case "load-usage": void loadUsageThenRender(); break;
      case "refresh-hosts": void refreshHosts(); break;
      case "refresh-hosting": refreshHosting(); break;
      case "refresh-remote":
        if (remote !== undefined) void refreshRemote(remote, scanMode === "deep");
        break;
      case "open-cleanup":
        if (remote !== undefined) openCleanup(remote, name => { void refreshRemote(name); });
        break;
    }
  });
}

// The same loads for every way of reaching a page. The first paint leaves the
// inventory to the poller, which starts right after it.
function startRouteLoads(route: Route, navigation: boolean): void {
  if (route.page === "runs") enterRuns();
  const loads = routeLoads(route);
  if (loads.hosting) refreshHosting();
  if (loads.usage) void loadUsage();
  if (loads.inventory && navigation) void refresh();
}

// ---- boot ----
function boot(): void {
  // Mutations request one follow-up refresh if a passive poll is already in
  // flight. Passive navigation/visibility events simply share that request.
  setActionDeps({ refresh: () => refresh(true), render });
  setConsoleRefresh(() => refresh(true));
  // Passive, like the refresh tick: must not wipe a form someone is typing in.
  setConsoleRepaint(() => { renderSidebar(false); renderDetail(false); });
  initModal();
  initConsole((instance, cmd) => { void op(instance, "term", { cmd }); });
  const detail = $("detail");
  initCsel(detail, $("mFields"));
  initRowMenu($("list"), runInstanceAction);
  initPageActions(detail);
  initInstanceUI(detail, activeInstanceName);
  initCreateForm(detail);
  initShareUI(detail);
  initStackSignIn(detail);
  const closeNavigation = initNavigation();
  initWorkspace(loadHosting, render, closeNavigation);
  initHostingUI();
  initHostsUI();
  initRunsUI();
  initRouter();

  // Static sidebar buttons (not data-link).
  $("newBtn").addEventListener("click", doCreate);
  $("startAll").addEventListener("click", () => { if (requireLocal("Start all")) void act("*", "start-all"); });
  $("stopAll").addEventListener("click", () => { if (requireLocal("Stop all")) void act("*", "stop-all"); });
  $("helpBtn").addEventListener("click", showHelp);
  $("termBtn").addEventListener("click", () => {
    if (!requireLocal("Terminal")) return;
    const inst = activeInstanceName() || (store.data.instances[0] && store.data.instances[0].name);
    if (!inst) { toast("create an instance first", "err"); return; }
    // The route callback opens the terminal once and retains its real opener.
    navigate(instancePath(inst, true));
  });

  // Re-render whenever the route changes (link clicks, back/forward, navigate()).
  onRoute((route) => {
    closeNavigation();
    render();
    startRouteLoads(route, true);
    if (route.page === "instance" && route.console) {
      // Deep-linked console: open the terminal for that instance.
      openTerminal(route.name);
    } else {
      consoleClose();
    }
  });

  // Initial paint from current URL, then start polling.
  render();
  startRouteLoads(currentRoute(), false);
  const r0 = currentRoute();
  if (r0.page === "instance" && r0.console) openTerminal(r0.name);
  startPolling();
}

// Wait 30s after a completed refresh before polling again. A 25s remote scan
// therefore produces roughly one request per minute, never stacked requests.
const POLL_MS = 30000;
let pollTimer = 0;
function startPolling(): void {
  const schedule = (): void => {
    window.clearTimeout(pollTimer);
    pollTimer = window.setTimeout(async () => {
      if (document.visibilityState === "visible") await refresh();
      schedule();
    }, POLL_MS);
  };
  void refresh().finally(schedule);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" &&
        (!store.sync.lastCompleted || Date.now() - store.sync.lastCompleted > POLL_MS)) {
      void refresh();
    }
  });
}

boot();
