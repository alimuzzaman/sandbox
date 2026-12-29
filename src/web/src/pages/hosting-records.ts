import { hostingAnchor, hostingTargetPath, stackPath } from "../router";
import type { HostingServer, HostingStack, HostingTarget, HostingView } from "../types";
import { humanReason, type Tone } from "../ui/hostlabels";
import { stackSegment } from "../ui/stack-route";

export const HOSTING_STATUSES = {
  all: "All",
  ready: "Ready",
  updating: "Updating",
  attention: "Needs attention",
  other: "Other",
} as const;

export const HOSTING_SORTS = {
  updated: "Last apply (newest)",
  name: "Name (A–Z)",
  expiry: "Expiry (soonest)",
} as const;

export interface HostingFilters {
  query: string;
  status: keyof typeof HOSTING_STATUSES;
  host: string;
  sort: keyof typeof HOSTING_SORTS;
}

type HostingStatus = {
  group: Exclude<HostingFilters["status"], "all">;
  label: string;
  tone: Tone;
  detail?: string;
};

type HostingRecord = HostingStack | HostingTarget;
export type HostingEntry = {
  record: HostingRecord;
  name: string;
  kind: "Stack" | "Hosted site";
  path: string;
  anchor: string;
  host: string;
  hostLabel: string;
  branch: string;
  status: HostingStatus;
  updated: number | null;
  expires: number | null;
  search: string;
};

export function endpointHasIssue(server: HostingServer): boolean {
  return server.state === "failed" || server.state === "instance_not_found" ||
    ["client_error", "server_error", "unreachable"].includes(server.health.status);
}

export function hostingStatus(record: HostingRecord): HostingStatus {
  const apply = record.last_apply;
  if (apply?.status === "failed")
    return { group: "attention", label: "Failed", tone: "bad", detail: humanReason(apply.reason) || "Last apply failed" };
  if (apply?.status === "applying" || record.servers.some(server => server.state === "applying"))
    return { group: "updating", label: "Updating", tone: "warn" };
  if (record.servers.some(endpointHasIssue))
    return { group: "attention", label: "Needs attention", tone: "bad", detail: "Endpoint issue recorded" };
  const revision = "slug" in record ? record.page_access?.revision_status : undefined;
  if (apply?.status === "unverified" || revision === "unverified")
    return { group: "attention", label: "Unverified", tone: "warn", detail: humanReason(apply?.reason) || "Delivery unverified" };
  if (record.servers.some(server => server.health.status === "checking"))
    return { group: "other", label: "Checking", tone: "quiet" };
  if (revision === "not_delivered")
    return { group: "other", label: "No revision delivered", tone: "quiet" };
  if (record.servers.length && record.servers.every(server =>
    ["serving", "redirecting"].includes(server.state) && ["up", "up_login", "redirect"].includes(server.health.status)))
    return { group: "ready", label: "Ready", tone: "good" };
  if (apply?.status === "succeeded")
    return { group: "other", label: "Applied", tone: "quiet", detail: "Endpoint health unconfirmed" };
  return { group: "other", label: "Unknown", tone: "quiet" };
}

export function hostingEntries(data: HostingView): HostingEntry[] {
  return [...data.stacks, ...data.targets].map(record => {
    const isStack = "slug" in record;
    const { project, environment, lifetime } = record;
    const name = isStack ? record.slug : project;
    const host = stackSegment(record);
    const branch = isStack ? record.ref_branch || record.ref : lifetime?.ref_branch || "";
    return {
      record, name, host, branch,
      hostLabel: host === "this-server" ? "This server" : host,
      kind: isStack ? "Stack" : "Hosted site",
      path: isStack ? stackPath(host, record.slug) : hostingTargetPath(host, project, environment),
      anchor: hostingAnchor(host, project, environment),
      status: hostingStatus(record),
      updated: record.last_apply?.finished_at || record.last_apply?.started_at || null,
      expires: lifetime?.classification === "recorded" ? lifetime.expires_at : null,
      search: [name, project, environment, record.remote, host, branch, lifetime?.owner,
        ...record.servers.map(server => server.hostname)].join(" ").toLowerCase(),
    };
  });
}

export function filterHostingEntries(entries: HostingEntry[], filters: HostingFilters): HostingEntry[] {
  const terms = filters.query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return entries.filter(entry =>
    (filters.status === "all" || entry.status.group === filters.status) &&
    (!filters.host || entry.host === filters.host) &&
    terms.every(term => entry.search.includes(term))
  ).sort((a, b) => {
    if (filters.sort === "updated" && a.updated !== b.updated) return (b.updated ?? 0) - (a.updated ?? 0);
    if (filters.sort === "expiry" && a.expires !== b.expires) {
      if (a.expires == null) return 1;
      if (b.expires == null) return -1;
      return a.expires - b.expires;
    }
    return a.name.localeCompare(b.name) || a.path.localeCompare(b.path);
  });
}
