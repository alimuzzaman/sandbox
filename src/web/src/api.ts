// Typed fetch wrappers for the Python /api endpoints.

import type {
  AppData, ActionResult, JobSnapshot, Usage, RemoteInventory, RemoteSummary, HostingView,
  ShareCreated, ShareList, ShareRevoked, ShareRefused, SharePartial,
  CleanupTier, CleanupPlanResult, CleanupApplyResult, CleanupRefused,
} from "./types";

async function getJSON<T>(path: string): Promise<T> {
  const r = await fetch(path);
  const body = await r.json() as T & { error?: string };
  if (!r.ok) throw new Error(body.error || `Request failed (${r.status})`);
  return body;
}

export const fetchData = () => getJSON<AppData>("/api/instances");
export const fetchRemotes = () =>
  getJSON<{ remotes: RemoteSummary[] }>("/api/remotes");
export const fetchUsage = () => getJSON<Usage>("/api/usage");
export const fetchHosting = () => getJSON<HostingView>("/api/hosting");
export const fetchRemote = (name: string, mode: "fast" | "deep" = "fast") =>
  getJSON<RemoteInventory>(`/api/remote/${encodeURIComponent(name)}${mode === "deep" ? "?deep=1" : ""}`);
export const fetchJob = (id: string, offset: number) =>
  getJSON<JobSnapshot>(`/api/job/${id}?offset=${offset}`);
export const fetchSnapshots = (name: string) =>
  getJSON<{ snapshots: string[] }>(`/api/snapshots/${name}`);

export async function postAction(
  payload: Record<string, unknown>,
): Promise<ActionResult> {
  const r = await fetch("/api/action", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  const body = await r.json() as ActionResult;
  if (!r.ok && !body.output) throw new Error(`Request failed (${r.status})`);
  return body;
}

// "Share this stack" (spec 081 follow-up). The server refuses a share request
// without this exact JSON body and panel header, or with an Origin other than
// its own (contracts/panel-http.md). The result is never cached or kept.
type ShareTarget = { remote: string; stack: string };
export type SignInResult = { ok: true; url: string; expires_at: number; one_time: true; user: string } | ShareRefused;

function signInUnavailable(): ShareRefused {
  return { ok: false, code: "sign_in_unavailable", message: "WordPress sign-in could not be confirmed. Check its status before requesting another link." };
}

const signInGuidance: Record<string, string> = {
  sign_in_stack_unknown: "This server records no such stack. Refresh the stack list.",
  sign_in_manifest_unavailable: "The stack's rendered manifest cannot be read. Re-run its stack up.",
  sign_in_target_mismatch: "Rendered manifest identity changed. Restore or reapply the recorded stack before signing in.",
  sign_in_not_declared: "Declare WordPress autologin user, service, container_path and request_path, then reapply the stack.",
  sign_in_private_route: "WordPress is behind a private gate. Use the existing stack access link.",
  sign_in_not_enabled: "Panel sign-in is off for this stack. Set share.agent_mint: true in its template and reapply, or use sb host login-url.",
  sign_in_wordpress_owner_root: "The stack's WordPress directory is owned by root, so sign-in will not run WordPress. Give it to the web server's user, then sign in again.",
  sign_in_owner_mismatch: "This panel does not run as the Sandbox server owner. Run the panel as the owner, then sign in again.",
  sign_in_remote_unavailable: "The recorded remote is unavailable. Restore its controller registration before signing in.",
  sign_in_wordpress_not_running: "The stack's WordPress container is not running. Start or reapply the stack, then sign in again.",
  sign_in_wordpress_failed: "WordPress refused the sign-in. The panel journal (journalctl --user -u sandbox-web) names the reason.",
  sign_in_docker_unavailable: "The server could not reach Docker. Check the Docker service, then sign in again.",
  sign_in_failed: "Sign-in failed unexpectedly. The panel journal (journalctl --user -u sandbox-web) names the error.",
};
const SIGN_IN_CODE = /^[a-z0-9_]{1,64}$/;

// A runtime migrate can prune the release an old panel process still runs from;
// the server then refuses with this exact code and reason (ui_dash.PANEL_RELEASE_MISSING).
const panelReleaseMissingGuidance =
  "The panel process is still running a pruned release. Restart the panel service: systemctl --user restart sandbox-web.service";

function signInRefusal(value: unknown): ShareRefused {
  if (typeof value === "object" && value !== null && !Array.isArray(value)
      && "ok" in value && value.ok === false
      && "code" in value && value.code === "sign_in_unavailable"
      && "reason" in value && value.reason === "panel_release_missing") {
    return { ok: false, code: "sign_in_unavailable", message: panelReleaseMissingGuidance };
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)
      || !("ok" in value) || value.ok !== false
      || !("code" in value) || typeof value.code !== "string" || !SIGN_IN_CODE.test(value.code)) return signInUnavailable();
  // Server text and URLs are never reflected; the code is, so a refusal can be told apart.
  const guidance = Object.prototype.hasOwnProperty.call(signInGuidance, value.code)
    ? signInGuidance[value.code]! : "WordPress sign-in failed.";
  return { ok: false, code: value.code, message: `${guidance} (${value.code})` };
}

async function signInJSON(response: Response): Promise<unknown> {
  if (!response.body) return null;
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0;
  let text = "";
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      size += chunk.value.byteLength;
      if (size > 8192) return null;
      text += decoder.decode(chunk.value, { stream: true });
    }
    return JSON.parse(text + decoder.decode()) as unknown;
  } finally {
    await reader.cancel();
    reader.releaseLock();
  }
}

// Only the immediate caller receives this URL. Malformed responses must never
// reach navigation, the polling store, logs, or a reflected error message.
function signInResponse(value: unknown): SignInResult {
  if (typeof value === "object" && value !== null && "ok" in value && value.ok === false)
    return signInRefusal(value);
  if (typeof value !== "object" || value === null || !("ok" in value) || value.ok !== true
      || !("url" in value) || typeof value.url !== "string" || value.url.length > 4096
      || !("expires_at" in value) || typeof value.expires_at !== "number"
      || !Number.isSafeInteger(value.expires_at) || value.expires_at <= Math.floor(Date.now() / 1000)
      || !("one_time" in value) || value.one_time !== true
      || !("user" in value) || typeof value.user !== "string"
      || !/^[\x21-\x7e]{1,60}$/.test(value.user)) return signInUnavailable();
  try {
    const url = new URL(value.url);
    if (!value.url.startsWith("https://") || /[\s\\\u0000-\u001f\u007f]/.test(value.url)
        || url.protocol !== "https:" || !url.hostname || url.username || url.password
        || url.search !== "?sandbox_autologin=1" || !/^#(?:[A-Za-z0-9_-]{43}|[A-Za-z0-9_-]{87})$/.test(url.hash))
      return signInUnavailable();
    return { ok: true, url: url.href, expires_at: value.expires_at, one_time: true, user: value.user };
  } catch {
    return signInUnavailable();
  }
}

export async function postSignIn(body: ShareTarget): Promise<SignInResult> {
  try {
    const response = await fetch('/api/hosting/sign-in', {
      method: 'POST', cache: 'no-store', credentials: 'same-origin', redirect: 'error',
      headers: { 'content-type': 'application/json', 'x-sandbox-panel': 'share' },
      body: JSON.stringify(body),
    });
    if (!response.ok && response.status !== 409) return signInUnavailable();
    const value = await signInJSON(response);
    return response.ok ? signInResponse(value) : signInRefusal(value);
  } catch {
    return signInUnavailable();
  }
}
export function postShare(body: ShareTarget & { action: "create"; entry?: "mail" }): Promise<ShareCreated | ShareRefused | SharePartial>;
export function postShare(body: ShareTarget & { action: "list" }): Promise<ShareList | ShareRefused>;
export function postShare(body: ShareTarget & { action: "revoke"; id: string }): Promise<ShareRevoked | ShareRefused | SharePartial>;
export async function postShare(body: ShareTarget & { action: string; id?: string; entry?: "mail" }): Promise<unknown> {
  let r: Response;
  try {
    r = await fetch("/api/hosting/share", {
      method: "POST", cache: "no-store", credentials: "same-origin", redirect: "error",
      headers: { "content-type": "application/json", "x-sandbox-panel": "share" },
      body: JSON.stringify(body),
    });
  } catch {
    return { ok: false, code: "panel_unreachable", message: "The panel could not be reached." };
  }
  try {
    return await r.json();
  } catch {
    return { ok: false, code: "share_failed", message: `Request failed (${r.status})` };
  }
}

export function postRemoteCleanup(
  body: { action: "plan"; remote: string; tier: CleanupTier },
): Promise<CleanupPlanResult | CleanupRefused>;
export function postRemoteCleanup(
  body: { action: "apply"; remote: string; tier: CleanupTier; plan_id: string; confirm: true },
): Promise<CleanupApplyResult | CleanupRefused>;
export async function postRemoteCleanup(
  body: { action: "plan" | "apply"; remote: string; tier: CleanupTier; plan_id?: string; confirm?: boolean },
): Promise<unknown> {
  let r: Response;
  try {
    r = await fetch("/api/remote/cleanup", {
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
      redirect: "error",
      headers: { "content-type": "application/json", "x-sandbox-panel": "cleanup" },
      body: JSON.stringify(body),
    });
  } catch {
    return { ok: false, code: "panel_unreachable", message: "The panel could not be reached." };
  }
  try {
    return await r.json();
  } catch {
    return { ok: false, code: "cleanup_failed", message: `Request failed (${r.status})` };
  }
}
