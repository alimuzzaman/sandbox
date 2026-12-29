// Plain-language labels for hosted targets and their spec 077 lifetimes
// (spec 076 follow-up). No runtime imports or DOM, so `node --test` covers it.
// Every label here is read-only text: nothing in the panel acts on a hosted target.

import type { RemoteStorage } from "../types";

export type Tone = "good" | "warn" | "bad" | "quiet";

export interface LifetimeLike {
  classification: "recorded" | "unclassified" | "unknown";
  reason: string | null;
  lifetime: "temporary" | "hosted" | "permanent" | null;
  owner: string | null;
  expires_at: number | null;
  canonical: boolean;
  reap_eligible: boolean;
  reap_reason: "expired" | "merged" | null;
  state: "active" | "reaping" | "reaped" | null;
  extended_count: number;
}

export const CPU_LABEL = "CPU (sample)";
export const CPU_TITLE = "A point-in-time sample from one docker stats read; a short spike can look like steady load.";
export const UNCLASSIFIED = "unclassified, protected";
export const NEAR_EXPIRY_SECONDS = 24 * 3600;

/** `required_evidence_missing` -> `required evidence missing`; anything odd -> "". */
export function humanReason(reason: string | null | undefined): string {
  return reason && /^[a-z][a-z0-9_]{0,63}$/.test(reason) ? reason.replace(/_/g, " ") : "";
}

/** The last apply as words. A target without a summary was applied before tracking. */
export function applyLabel(status: string | null | undefined, reason: string | null | undefined,
  recorded: boolean): { text: string; tone: Tone } {
  const why = humanReason(reason);
  if (!status) return recorded ? { text: "unknown", tone: "quiet" } : { text: "applied before tracking", tone: "quiet" };
  if (status === "unverified")
    return { text: `applied · delivery unverified${why ? ` (${why})` : ""}`, tone: "warn" };
  if (status === "failed") return { text: `failed${why ? ` (${why})` : ""}`, tone: "bad" };
  if (status === "succeeded") return { text: "succeeded", tone: "good" };
  if (status === "applying") return { text: "applying", tone: "warn" };
  return { text: status, tone: "quiet" };
}

function span(seconds: number): string {
  const days = Math.floor(seconds / 86400), hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days) return hours ? `${days} d ${hours} h` : `${days} d`;
  if (hours) return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
  return `${minutes} min`;
}

/** "2 h 5 min left", "expired 1 h ago"; "" when there is no expiry. */
export function timeLeft(expiresAt: number | null | undefined, now: number): string {
  if (expiresAt == null) return "";
  const left = Math.round(expiresAt - now);
  if (left < 0) return `expired ${span(-left)} ago`;
  if (left < 60) return "under a minute left";
  return `${span(left)} left`;
}

/** "bad" for reapable or expired copies, "warn" within a day of expiry. */
export function expiryTone(view: LifetimeLike | undefined, now: number): Tone {
  if (!view || view.classification !== "recorded" || view.lifetime !== "temporary") return "quiet";
  if (view.reap_eligible || (view.expires_at != null && view.expires_at <= now)) return "bad";
  if (view.expires_at != null && view.expires_at - now < NEAR_EXPIRY_SECONDS) return "warn";
  return "quiet";
}

export function lifetimeLabel(view: LifetimeLike | undefined): string {
  if (!view || (view.classification === "unknown" && view.reason !== "loading")) return "lifetime unknown";
  if (view.classification === "unknown") return "lifetime loading…";
  if (view.classification !== "recorded" || !view.lifetime) return UNCLASSIFIED;
  return view.canonical ? `${view.lifetime} · main copy` : view.lifetime;
}

export const MAIN_COPY_TITLE = "The canonical copy for this project; cleanup of temporary copies never removes it.";

export const READY_TO_CLEAN = "Ready to clean up";

/** Only a valid record can ever read as ready to clean up (reap-eligible). */
export function reapLabel(view: LifetimeLike | undefined): string {
  if (!view || view.classification === "unknown") return "Unknown";
  if (view.classification !== "recorded") return "Protected";
  return view.reap_eligible ? `${READY_TO_CLEAN}${view.reap_reason ? ` (${view.reap_reason})` : ""}` : "Active";
}

/** Copies the server would remove on its next cleanup pass, or is removing now. */
export function cleanupDueCount(rows: LifetimeLike[]): number {
  return rows.filter(row => row.classification === "recorded" &&
    (row.reap_eligible || row.state === "reaping")).length;
}

/** A host inventory's evidence in plain words: how much was read, and how. */
export function snapshotLabel(status: string | null | undefined, mode: string | null | undefined): string {
  const scan = mode === "deep" ? "Full scan" : "Quick snapshot";
  if (status === "complete") return scan;
  if (status === "partial") return `${scan} · some values unknown`;
  return "Snapshot unavailable";
}

const storageEvidenceLabels: Record<string, string> = {
  attributed_drift: "Size changes during the scan",
  capacity_drift: "Disk usage changes during the scan",
  container_storage: "Container storage",
  deleted_open: "Deleted files still open",
  directory: "Folder sizes",
  workspace_ownership: "Workspace ownership",
};

export function storageEvidenceNotes(storage: RemoteStorage | null | undefined): string[] {
  if (!storage) return [];
  const notes = new Set<string>();
  for (const item of [...(storage.category_outcomes || []), ...(storage.attribution_gaps || [])]) {
    const { category, status, reason } = item;
    if (!category || status === "complete" || status === "measured" || status === "not_selected") continue;
    if (reason === "fast_mode_engine_inventory_skipped") {
      notes.add("The quick snapshot skips Docker inventory.");
      continue;
    }
    const name = Object.prototype.hasOwnProperty.call(storageEvidenceLabels, category)
      ? storageEvidenceLabels[category] : humanReason(category);
    if (!name) continue;
    const explanation = reason === "fast_mode_skipped" ? "skipped in the quick snapshot"
      : [humanReason(status), humanReason(reason)].filter(Boolean).join(", ");
    notes.add(`${name}: ${explanation || "unavailable"}.`);
  }
  if (storage.attribution_status === "partial" && !storage.attribution_gaps?.length) {
    notes.add("The server did not report which disk measurements are incomplete.");
  }
  if (storage.status === "partial" && !notes.size) {
    notes.add("The server did not report which storage checks are incomplete.");
  }
  return [...notes];
}

export interface FolderIndexLike { complete?: boolean; age_seconds?: number | null }
export interface IndexRefreshLike { running?: boolean; started_at?: string | null }

// The daily cleanup rebuilds the index, so two days means a run was missed.
const INDEX_MAX_AGE_SECONDS = 48 * 3600;

const ageWords = (seconds: number): string => {
  const [value, unit] = seconds < 3600 ? [Math.round(seconds / 60), "minute"]
    : seconds < 48 * 3600 ? [Math.round(seconds / 3600), "hour"] : [Math.round(seconds / 86400), "day"];
  return `${value} ${unit}${value === 1 ? "" : "s"}`;
};

/**
 * Whether the folder scan behind the storage breakdown can be trusted, and the
 * sentence to show with it. Without a finished, recent scan, "not explained"
 * is only the part of the disk nobody has looked at yet.
 */
export function folderScan(index: FolderIndexLike | null | undefined, refresh: IndexRefreshLike | null | undefined,
                           nowMs = Date.now()): { measured: boolean; note: string } {
  const age = index?.age_seconds;
  const known = typeof age === "number";
  const measured = known && index?.complete === true && age <= INDEX_MAX_AGE_SECONDS;
  const last = measured ? `Folders last scanned ${ageWords(age)} ago.`
    : !known ? "No folder scan has been saved on this server yet."
    : index?.complete ? `The last finished folder scan is ${ageWords(age)} old.`
    : `The last folder scan, ${ageWords(age)} ago, stopped before it finished.`;
  const started = refresh?.started_at ? Date.parse(refresh.started_at) : NaN;
  const next = refresh?.running
    ? ` A new scan is running${Number.isFinite(started) ? `, started ${ageWords(Math.max(0, (nowMs - started) / 1000))} ago` : ""}.`
    : measured ? "" : " Full rescan starts one; a large server takes 20 minutes or more.";
  return { measured, note: last + next };
}

export type NavKey = "overview" | "hosting" | "instances" | "runs" | "usage" | "settings";

/** Primary sections. A server that hosts apps leads with them. */
export function navOrder(serverMode: boolean): NavKey[] {
  return serverMode ? ["hosting", "overview", "runs", "instances", "usage", "settings"]
    : ["overview", "instances", "hosting", "runs", "usage", "settings"];
}

/** "Start all" / "Stop all" act on Sandbox dev instances only; hide them when there are none. */
export function showBulkActions(devInstances: number): boolean {
  return devInstances > 0;
}

export function hostedCountText(total: number | null | undefined, running: number | null | undefined): string {
  if (!total) return "";
  // null: the host is still reading its containers, so nothing is known yet.
  return `${total} hosted app${total === 1 ? "" : "s"} · ${running == null ? "checking…" : running} running`;
}

// The same order the server uses for /hosting: temporary copies first,
// reapable ones before the rest, soonest expiry first; unclassified last.
export function lifetimeRank(view: LifetimeLike | undefined): number {
  if (!view || view.classification === "unknown") return 4;
  if (view.classification !== "recorded") return 5;
  if (view.lifetime === "temporary") return view.reap_eligible ? 0 : 1;
  return view.lifetime === "hosted" ? 2 : view.lifetime === "permanent" ? 3 : 4;
}

export function compareLifetimes(a: LifetimeLike | undefined, b: LifetimeLike | undefined): number {
  const rank = lifetimeRank(a) - lifetimeRank(b);
  if (rank) return rank;
  const ea = a?.expires_at ?? Number.POSITIVE_INFINITY, eb = b?.expires_at ?? Number.POSITIVE_INFINITY;
  if (ea !== eb) return ea < eb ? -1 : 1;
  return (a?.owner || "").localeCompare(b?.owner || "");
}
