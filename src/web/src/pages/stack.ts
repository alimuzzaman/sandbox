// One stack and its direct shared stacks, using the existing hosting poller.
import { esc } from "../dom";
import { store } from "../state";
import { hostingPath, stackPath } from "../router";
import { hostingEvidence, hostingView, stackCard, stackStatusBadge } from "./hosting";
import { hostingStatus } from "./hosting-records";
import type { HostingStack } from "../types";
import { resolveStack, stackSegment } from "../ui/stack-route";
import { factRows } from "../ui/stackfacts";

// A shared stack is looked up by its exact segment only: the remote-name alias
// is for addresses built from /api/hosting, never for mixing record sources.
function findShared(remote: string, slug: string): HostingStack | undefined {
  return store.hosting?.stacks.find(stack => stack.slug === slug && stackSegment(stack) === remote);
}

export function stackView(remote: string, slug: string): string {
  const match = store.hosting ? resolveStack(store.hosting.stacks, remote, slug) : undefined;
  if (match && match.remote !== remote) {
    // A link built from /api/hosting names this server's remote; show the canonical URL.
    history.replaceState(history.state, "", stackPath(match.remote, slug) + location.search + location.hash);
    remote = match.remote;
  }
  const stack = match?.stack;
  const back = `<a data-link data-hosting-close href="${hostingPath()}" class="hosting-link">← All stacks and sites</a>`;
  const head = `<header class="hosting-inspector-header">${back}
    <div class="hosting-heading">
      <h1 id="hosting-inspector-heading" tabindex="-1">${esc(slug)}</h1>
      ${stack ? stackStatusBadge(hostingStatus(stack)) : ""}
    </div>
    <div class="hosting-heading">
      <p class="hosting-meta">${esc(stack ? `${stack.project} · ${stack.environment}` : remote === "this-server" ? "This server" : remote)}</p>
      <button type="button" class="hosting-button" data-page-action="refresh-hosting">Refresh stack</button>
    </div></header>`;
  let content: string;
  if (!store.hosting) content = store.hostingError ? "" : '<p class="hosting-muted" role="status">Loading stack…</p>';
  else if (!stack) content = `<p class="hosting-muted" role="status">The loaded records for this host do not include stack ${esc(slug)}. Refresh or return to all stacks to check its current location.</p>`;
  else {
    const shared = (stack.page_access?.uses || []).map(name => {
      const used = findShared(remote, name);
      return `<details class="hosting-disclosure"><summary>Shared stack · ${esc(name)}</summary>${used ?
        `<a data-link href="${esc(stackPath(stackSegment(used), name))}" class="hosting-link">Open shared stack</a>${stackCard(used, "h3")}` :
        `<p class="hosting-muted">Shared stack ${esc(name)} is missing from this controller's records.</p>`}</details>`;
    }).join("");
    const facts = factRows(stack.page_access?.facts).map(row => {
      const value = row.href
        ? `<a href="${esc(row.href)}" target="_blank" rel="noopener noreferrer" class="hosting-link">${esc(row.text)}</a>`
        : esc(row.text);
      const open = row.stackPath
        ? ` <a data-link href="${esc(row.stackPath)}" class="hosting-link">Open stack</a>` : "";
      return `<div><dt>${esc(row.label)}</dt><dd>${value}${open}</dd></div>`;
    }).join("");
    const connected = facts
      ? `<section class="hosting-inspector-section"><h2>Connected to</h2><dl class="hosting-fields">${facts}</dl></section>` : "";
    content = `${stackCard(stack)}${connected}${shared}`;
  }
  return hostingView({ path: stackPath(remote, slug), inspector: head + hostingEvidence() + content });
}
