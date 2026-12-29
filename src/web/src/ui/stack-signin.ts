import { esc } from "../dom.ts";
import { postSignIn } from "../api.ts";
import type { HostingServer, HostingStack } from "../types";
import { theme } from "../theme.ts";
import { toast } from "./toast.ts";

type StackSignInTarget = Pick<HostingStack, "remote" | "slug" | "page_access"> & {
  servers?: Array<Pick<HostingServer, "hostname" | "primary">>;
};
// Only identities are retained, never one-time URLs. Polling may replace buttons.
const pendingSignIns = new Set<string>();
const preconnectedHosts = new Set<string>();
const SIGN_IN_HOST = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const signInKey = (remote: string, stack: string): string => JSON.stringify([remote, stack]);

function normalizeSignInHost(raw: string | undefined | null): string | null {
  if (!raw) return null;
  const host = raw.trim().toLowerCase().replace(/\.$/, "");
  return host.length <= 253 && SIGN_IN_HOST.test(host) ? host : null;
}

export function primarySignInHost(stack: Pick<StackSignInTarget, "servers">): string | null {
  const servers = stack.servers;
  if (!servers || !servers.length) return null;
  const primary = servers.find(server => server.primary) || servers[0];
  return normalizeSignInHost(primary?.hostname);
}

function appendPreconnectLinks(
  doc: Document | null | undefined,
  rawHost: string | null | undefined,
  seen?: Set<string>,
): void {
  const host = normalizeSignInHost(rawHost);
  if (!host || !doc?.head) return;
  if (seen) {
    if (seen.has(host)) return;
    seen.add(host);
  }
  const origin = `https://${host}`;
  for (const rel of ["preconnect", "dns-prefetch"] as const) {
    const link = doc.createElement("link");
    link.rel = rel;
    link.href = origin;
    doc.head.appendChild(link);
  }
}

export function preconnectSignIn(button: HTMLButtonElement): void {
  try {
    appendPreconnectLinks(document, button.dataset.host, preconnectedHosts);
  } catch { /* ignore restricted documents */ }
}

function injectPopupPreconnect(tab: Window, host: string | null): void {
  try {
    appendPreconnectLinks(tab.document, host);
  } catch { /* ignore restricted popup documents */ }
}

export function stackSignInAction(stack: StackSignInTarget): string {
  const status = stack.page_access?.sign_in;
  const quiet = theme.quiet;
  if (!status?.available) {
    const reason = status?.message || "Sign-in availability is unknown. Refresh this stack page on its controller.";
    const reasonId = `stack-signin-${stack.remote}-${stack.slug}`;
    return `<div class="mt-2 text-left sm:text-right"><button type="button" disabled aria-describedby="${esc(reasonId)}" class="cursor-not-allowed text-[13px] ${quiet}" title="${esc(reason)}">WordPress admin</button><p id="${esc(reasonId)}" class="mt-0.5 text-[11px] ${quiet}">${esc(reason)}</p></div>`;
  }
  const pending = pendingSignIns.has(signInKey(stack.remote, stack.slug));
  const host = primarySignInHost(stack);
  const hostAttrs = host ? ` data-host="${esc(host)}"` : "";
  return `<div class="mt-2 text-left sm:text-right"><button type="button" data-signin data-remote="${esc(stack.remote)}" data-stack="${esc(stack.slug)}"${hostAttrs} ${pending ? "disabled" : ""} class="text-[13px] text-blue-700 hover:underline dark:text-blue-300">${pending ? "Opening WordPress admin…" : "WordPress admin"}</button><p role="status" class="mt-0.5 text-[11px] ${quiet}">${pending ? "Waiting for the one-time sign-in response." : "Opens a fresh one-time login."}</p></div>`;
}

export function signInPendingPage(stack: string): string {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="light dark"><title>Opening WordPress admin…</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#fafafa;color:#171717}.card{width:min(420px,calc(100vw - 32px));padding:22px 24px;border-radius:12px;border:1px solid #e5e5e5;background:#fff;box-sizing:border-box}.head{display:flex;align-items:center;gap:10px}.title{font-size:15px;font-weight:600}.spin{width:16px;height:16px;border-radius:9999px;border:2px solid rgba(127,127,127,.3);border-top-color:#2563eb;animation:s .7s linear infinite;flex:none}@keyframes s{to{transform:rotate(360deg)}}.steps{margin:16px 0 0;padding:0;list-style:none;display:grid;gap:8px;font-size:13px}.step{display:flex;align-items:center;gap:8px;opacity:.55}.step[data-state=active],.step[data-state=done]{opacity:1}.dot{width:8px;height:8px;border-radius:9999px;background:currentColor;opacity:.4;flex:none}.step[data-state=active] .dot{background:#2563eb;opacity:1}.step[data-state=done] .dot{background:#16a34a;opacity:1}.note{margin:14px 0 0;font-size:13px;opacity:.75}@media(prefers-color-scheme:dark){body{background:#0a0a0a;color:#f5f5f5}.card{background:#111;border-color:#262626}.spin{border-top-color:#60a5fa}.step[data-state=active] .dot{background:#60a5fa}.step[data-state=done] .dot{background:#4ade80}}</style></head><body><main class="card"><div class="head"><span class="spin" aria-hidden="true"></span><div class="title">Opening WordPress admin for ${esc(stack)}…</div></div><ol class="steps"><li id="sb-step-1" class="step" data-state="active"><span class="dot" aria-hidden="true"></span><span>Preparing a one-time login link.</span></li><li id="sb-step-2" class="step" data-state="pending"><span class="dot" aria-hidden="true"></span><span>Signing into WordPress.</span></li><li id="sb-step-3" class="step" data-state="pending"><span class="dot" aria-hidden="true"></span><span>Opening WordPress dashboard.</span></li></ol><p id="sb-note" class="note">Verifying stack and minting one-time sign-in…</p></main></body></html>`;
}

export function advancePendingPage(doc: Document | null | undefined, user: string): void {
  if (!doc) return;
  const step1 = doc.getElementById("sb-step-1");
  const step2 = doc.getElementById("sb-step-2");
  const note = doc.getElementById("sb-note");
  if (step1) step1.setAttribute("data-state", "done");
  if (step2) step2.setAttribute("data-state", "active");
  if (note) note.textContent = `One-time sign-in ready for ${user}. Signing into WordPress…`;
}

function showDesktopSignInLink(url: URL): void {
  const dialog = document.createElement("dialog");
  dialog.className = `m-auto max-w-sm p-5 ${theme.panel}`;
  dialog.setAttribute("aria-label", "WordPress sign-in ready");
  dialog.innerHTML = `<p class="${theme.label}">Continue to WordPress admin in your browser.</p>
    <form method="dialog" class="mt-4 flex flex-wrap items-center justify-end gap-2">
      <button type="submit" class="${theme.button}">Cancel</button>
      <a class="${theme.primary}" rel="noreferrer" autofocus>Open WordPress admin</a>
    </form>`;
  const link = dialog.querySelector("a")!;
  link.href = url.href;
  // Give the desktop shell the native anchor navigation before dismissing it.
  link.addEventListener("click", () => setTimeout(() => dialog.close(), 0), { once: true });
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  document.body.append(dialog);
  dialog.showModal();
}

export function initStackSignIn(detail: HTMLElement): void {
  const preconnect = (event: Event): void => {
    const button = event.target;
    if (button instanceof HTMLButtonElement && button.matches("[data-signin][data-host]")) preconnectSignIn(button);
  };
  detail.addEventListener("focus", preconnect, true);
  detail.addEventListener("pointerenter", preconnect, true);
  detail.addEventListener("click", event => {
    if (!(event.target instanceof Element)) return;
    const button = event.target.closest<HTMLButtonElement>("button[data-signin]");
    if (button && !button.matches(":disabled")) void signInStack(button);
  });
}

export async function signInStack(button: HTMLButtonElement): Promise<void> {
  const remote = button.dataset.remote, stack = button.dataset.stack;
  if (!remote || !stack || button.disabled) return;
  const key = signInKey(remote, stack);
  if (pendingSignIns.has(key)) { toast('WordPress sign-in is already pending for this stack.', 'info'); return; }
  let tab: Window | null = null;
  if (!window.sandboxDesktop) {
    tab = window.open('about:blank', '_blank');
    if (!tab) { toast('Allow popups to open WordPress admin.', 'err'); return; }
    try {
      tab.document.open();
      tab.document.write(signInPendingPage(stack));
      tab.document.close();
      injectPopupPreconnect(tab, button.dataset.host || null);
    } catch { /* ignore restricted popup documents */ }
    tab.opener = null;
  }
  pendingSignIns.add(key);
  button.disabled = true;
  button.textContent = 'Opening WordPress admin…';
  try {
    const result = await postSignIn({ remote, stack });
    if (!result.ok) throw new Error(result.message);
    const url = new URL(result.url);
    if (url.protocol !== 'https:' || url.username || url.password) throw new Error('Invalid sign-in response.');
    if (tab) {
      try { advancePendingPage(tab.document, result.user); } catch { /* ignore restricted popup documents */ }
      tab.location.replace(url.href);
    } else showDesktopSignInLink(url);
  } catch (error) {
    tab?.close();
    toast(error instanceof Error ? error.message : 'Sign-in unavailable. Check this stack\'s WordPress autologin setup.', 'err');
  } finally {
    pendingSignIns.delete(key);
    button.disabled = false;
    button.textContent = 'WordPress admin';
    // Update only still-available matching controls, without replacing focused DOM.
    document.querySelectorAll<HTMLButtonElement>('[data-signin]').forEach(current => {
      if (current.dataset.remote !== remote || current.dataset.stack !== stack) return;
      current.disabled = false;
      current.textContent = 'WordPress admin';
      if (current.nextElementSibling) current.nextElementSibling.textContent = 'Opens a fresh one-time login.';
    });
  }
}
