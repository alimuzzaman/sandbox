import { $, esc } from "../dom";
import { store } from "../state";
import { currentRoute, instancePath, navigate, remoteInstancePath, remotePath, stackPath } from "../router";
import type { SandboxDesktopApi } from "../types";
import { stackSegment } from "./stack-route";

const layouts = ["workspace", "infrastructure", "native"];
const colors = ["auto", "light", "dark"];
const system = window.matchMedia("(prefers-color-scheme: dark)");

type Preference = "layout" | "color";
interface AppearanceBridge {
  read(): Promise<Record<Preference, string>>;
  write(name: Preference, value: string): Promise<unknown>;
}

function preference(key: string, options: string[]): string {
  try {
    const value = localStorage.getItem("sandbox." + key);
    if (value && options.includes(value)) return value;
  } catch { /* Private contexts can disable storage. */ }
  return options[0];
}

function options(values: string[]): string {
  return values.map(value => `<option value="${value}">${value[0].toUpperCase() + value.slice(1)}</option>`).join("");
}

export function settingsView(): string {
  const choices = (id: string, label: string, values: string[]) => {
    const selected = ($(id) as HTMLSelectElement).value;
    return `<fieldset><legend>${label}</legend><div>${values.map(value =>
      `<button type="button" data-setting="${id}" value="${value}" aria-pressed="${selected === value}">${value}</button>`
    ).join("")}</div></fieldset>`;
  };
  const connections = store.data.remotes.map(remote => `
    <a href="${remotePath(remote.name)}" data-link>
      <strong>${esc(remote.name)}</strong>
      <span>${remote.local ? "This server" : remote.control_ready ? "Control ready" :
        remote.provisioned ? "Check connection" : "Setup incomplete"} ›</span>
    </a>`).join("");
  return `<div class="sb-settings"><h1>Settings</h1>
    <section><h2>Appearance</h2><p>Saved on this device. Auto follows your system and uses dark mode for Infrastructure.</p>
      ${choices("workspaceLayout", "Layout", layouts)}
      ${choices("workspaceColor", "Color mode", colors)}
    </section>
    <section><h2>Connections</h2><p>Open a host for inventory, storage and connection details.</p>
      ${store.sync.error ? '<p role="status">The latest refresh was incomplete. Connections may be missing.</p>' : ""}
      ${connections || (store.localLoaded ? "<p>No registered hosts reported.</p>" : "<p>Loading hosts…</p>")}
      <p>Manage hosts from the CLI with <code>sb remote --help</code>.</p>
    </section></div>`;
}

export function initWorkspace(loadHosting: () => Promise<void>, render: () => void, closeNavigation: () => void): void {
  $("appTitle").innerHTML = `
    <a class="workspace-logo" href="/" data-link>
      <svg aria-hidden="true" width="30" height="30" viewBox="0 0 30 30" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linejoin="round">
        <path d="M11 10V4h15v15h-6M18 19v7H4V11h14v5M8 19h7"/>
      </svg>Sandbox
    </a>
    <button id="workspaceSearch" type="button" aria-haspopup="dialog">
      <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
      <span>Search stacks, instances, hosts…</span><kbd>⌘ / Ctrl K</kbd>
    </button>
    <select id="workspaceLayout" aria-label="Dashboard layout">${options(layouts)}</select>
    <select id="workspaceColor" aria-label="Color mode">${options(colors)}</select>`;
  const layout = $("workspaceLayout") as HTMLSelectElement;
  const color = $("workspaceColor") as HTMLSelectElement;
  const desktop: (SandboxDesktopApi & { readonly appearance?: AppearanceBridge }) | undefined =
    window.sandboxDesktop;
  const appearance = desktop?.appearance;
  const controls = [["layout", layout, layouts], ["color", color, colors]] as const;
  for (const [name, control, values] of controls) {
    control.value = appearance ? values[0] : preference(name, values);
  }
  function apply(): void {
    const root = document.documentElement;
    root.dataset.layout = layout.value;
    const dark = color.value === "dark" ||
      (color.value === "auto" && (layout.value === "infrastructure" || system.matches));
    root.classList.toggle("dark", dark);
  }
  apply();
  const changed = new Set<Preference>();
  let saving = Promise.resolve();
  if (appearance) {
    void appearance.read().then(saved => {
      for (const [name, control, values] of controls) {
        if (!changed.has(name) && values.includes(saved[name])) control.value = saved[name];
      }
      apply();
      if (currentRoute().page === "settings") render();
    }).catch(() => { /* Defaults are already applied. */ });
  }
  system.addEventListener("change", apply);
  $("detail").addEventListener("click", event => {
    const button = (event.target as Element).closest<HTMLButtonElement>("button[data-setting]");
    if (!button) return;
    const control = button.dataset.setting === layout.id ? layout : button.dataset.setting === color.id ? color : null;
    if (!control || ![...control.options].some(option => option.value === button.value)) return;
    control.value = button.value;
    control.dispatchEvent(new Event("change"));
  });
  for (const [name, control, values] of controls) {
    control.addEventListener("change", () => {
      const value = control.value;
      if (!values.includes(value)) return;
      if (appearance) {
        changed.add(name);
        // Keep rapid selections in order across asynchronous native writes.
        saving = saving.then(async () => { await appearance.write(name, value); })
          .catch(() => { /* Session only if the app cannot write. */ });
      } else {
        try { localStorage.setItem("sandbox." + name, value); } catch { /* session only */ }
      }
      apply();
      render();
    });
  }

  const dialog = document.createElement("dialog");
  dialog.id = "workspacePalette";
  dialog.setAttribute("aria-label", "Go to");
  dialog.innerHTML = `<form method="dialog">
    <input type="search" placeholder="Find a page, stack, host or instance" aria-label="Search Sandbox" autocomplete="off">
    <button type="submit">Esc</button></form><nav aria-label="Results"></nav><p role="status"></p>`;
  document.body.append(dialog);
  const input = dialog.querySelector("input")!;
  const results = dialog.querySelector("nav")!;
  const status = dialog.querySelector("p")!;
  let loading = false;
  function showMatches(): void {
    const links = [
      ["Overview", "All hosts", "/"], ["Stacks & sites", "Inventory", "/hosting"],
      ["Runs", "Job history", "/runs"], ["Dev instances", "Local", "/host/local"],
      ["Create instance", "Local", "/create"], ["Usage & feedback", "Agent activity", "/usage"],
      ["Settings", "Appearance and connections", "/settings"],
    ];
    for (const stack of store.hosting?.stacks ?? []) {
      links.push([stack.slug, "Stack · " + stack.remote, stackPath(stackSegment(stack), stack.slug)]);
    }
    for (const instance of store.data.instances) links.push([instance.name, "Local", instancePath(instance.name)]);
    for (const host of store.data.remotes) {
      links.push([host.name, "Host", remotePath(host.name)]);
      links.push([host.name + " storage", "Storage", remotePath(host.name) + "/storage"]);
      for (const row of store.remote[host.name]?.instances?.rows ?? []) {
        links.push([row.name, "Instance · " + host.name, remoteInstancePath(host.name, row.name)]);
      }
    }
    const query = input.value.trim().toLowerCase();
    const matches = links.filter(([name, kind]) => (name + " " + kind).toLowerCase().includes(query));
    results.innerHTML = matches.map(([name, kind, href]) =>
      `<a href="${esc(href)}" data-link><span>${esc(name)}</span><small>${esc(kind)}</small></a>`).join("");
    status.textContent = loading ? "Loading stacks…" : store.hostingError ? "Stack inventory unavailable" :
      matches.length ? "" : "No matching pages or resources";
  }
  function open(): void {
    if (dialog.open) return;
    closeNavigation();
    input.value = "";
    dialog.showModal();
    input.focus();
    loading = !store.hosting;
    showMatches();
    if (loading) void loadHosting().finally(() => {
      loading = false;
      if (dialog.open && document.activeElement === input) showMatches();
    });
  }
  $("workspaceSearch").addEventListener("click", open);
  input.addEventListener("input", showMatches);
  results.addEventListener("click", event => {
    if ((event.target as Element).closest("a")) dialog.close();
  });
  dialog.addEventListener("keydown", event => {
    if (event.key === "Enter" && event.target === input) {
      event.preventDefault();
      const first = results.querySelector("a");
      if (first) {
        dialog.close();
        navigate(first.getAttribute("href")!);
      }
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    const items = [input, ...results.querySelectorAll("a")];
    const index = items.findIndex(item => item === document.activeElement);
    items[(index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus();
  });
  document.addEventListener("keydown", event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k" && !event.isComposing &&
        $("modal").classList.contains("hidden")) {
      event.preventDefault();
      open();
    }
  });
}
