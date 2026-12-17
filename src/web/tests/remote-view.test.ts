import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import { runInNewContext } from "node:vm";
import { esc } from "../src/dom.ts";
import { folderScan, storageEvidenceNotes } from "../src/ui/hostlabels.ts";

const source = readFileSync(new URL("../src/pages/remote.ts", import.meta.url), "utf8")
  .replace(/^import[\s\S]*?;$/gm, "")
  .replace(/^export /gm, "");

const renderRemoteView = (name: string, data: unknown, remotes: Array<{ name: string; local?: boolean }> = []) => {
  const store = {
    data: { remotes },
    remoteBusy: {} as Record<string, boolean>,
  };
  const { remoteView } = runInNewContext(
    stripTypeScriptTypes(source, { mode: "strip" }) + "\n({ remoteView })",
    {
      esc,
      store,
      theme: { page: "p", shell: "s", label: "l", muted: "m", quiet: "q", button: "b", primary: "pr", panel: "pn", inset: "in" },
      hostRail: () => "",
      hostedTargetsSection: () => "",
      localHostPath: () => "/host/local",
      remoteInstancePath: (r: string, i: string) => `/remote/${r}/${i}`,
      remotePath: (r: string) => `/remote/${r}`,
      remoteLabel: (r: string) => r,
      CPU_LABEL: "CPU",
      CPU_TITLE: "CPU title",
      snapshotLabel: () => "Live snapshot",
      folderScan,
      storageEvidenceNotes,
    },
  ) as { remoteView: (n: string, d?: unknown, s?: string) => string };
  return remoteView(name, data);
};

const minimalInventory = {
  evidence_status: "complete",
  scan_mode: "fast",
  instances: { total: 0, running: 0, stopped: 0, rows: [] },
  host: { disk_used_bytes: 100, disk_total_bytes: 200, disk_free_bytes: 100 },
  storage: {
    status: "complete",
    attribution_status: "complete",
    capacity: { used_bytes: 100, available_bytes: 100 },
  },
  process_view: { apps: [], processes: [] },
  containers: { rows: [] },
};

const decodeHtmlAttr = (value: string): string =>
  value
    .replaceAll("&quot;", '"')
    .replaceAll("&#39;", "'")
    .replaceAll("&lt;", "<")
    .replaceAll("&gt;", ">")
    .replaceAll("&amp;", "&");

test("remoteView escapes JSON-quoted host names inside double-quoted onclick attributes", () => {
  const html = renderRemoteView("xspeed-dev", minimalInventory);

  assert.match(html, /onclick="sb\.openCleanup\(&quot;xspeed-dev&quot;\)"/);
  assert.match(html, /onclick="sb\.refreshRemote\(&quot;xspeed-dev&quot;\)"/);
  assert.match(html, /onclick="sb\.refreshRemote\(&quot;xspeed-dev&quot;,true\)"/);
});

test("remoteView prevents quote breakout and emits valid JS handlers for adversarial names", () => {
  const adversarial = 'evil"x<\'&>';
  const html = renderRemoteView(adversarial, minimalInventory);
  const onclicks = [...html.matchAll(/onclick="([^"]*)"/g)].map((m) => m[1]);

  assert.equal(onclicks.length, 3);
  for (const attr of onclicks) {
    assert.ok(!attr.includes('"'), `unescaped quote remained in attribute: ${attr}`);
    const js = decodeHtmlAttr(attr);
    // Compiles without SyntaxError when browser parses the decoded attribute.
    assert.doesNotThrow(() => new Function(js));
  }
});

test("the storage breakdown hides sums from an old or unfinished folder scan", () => {
  const view = (directory_index: unknown) => renderRemoteView("xspeed-dev", {
    ...minimalInventory,
    storage: {
      ...minimalInventory.storage, directory_index,
      reconciliation: { accounted_bytes: 45 * 1024 ** 3, residual_unexplained_bytes: 125 * 1024 ** 3,
        directory_allocated_bytes: 45 * 1024 ** 3, deleted_open_bytes: 0 },
    },
  });
  const old = view({ source: "cache", complete: false, stale: true, age_seconds: 948715 });
  assert.doesNotMatch(old, /125\.0 GiB|45\.0 GiB/);
  assert.equal(old.match(/not measured yet/g)?.length, 3);
  assert.match(old, /stopped before it finished/);
  const fresh = view({ source: "cache", complete: true, stale: true, age_seconds: 12 * 3600 });
  assert.match(fresh, /125\.0 GiB/);
  assert.match(fresh, /last scanned 12 hours ago/);
});

test("the storage breakdown shows missing evidence beside a complete folder scan", () => {
  const view = renderRemoteView("xspeed-dev", {
    ...minimalInventory,
    storage: {
      ...minimalInventory.storage, status: "partial", attribution_status: "partial",
      directory_index: { source: "cache", complete: true, age_seconds: 300 },
      reconciliation: { accounted_bytes: 1024 },
      category_outcomes: [{ category: "docker_images", status: "not_measured",
        reason: "fast_mode_engine_inventory_skipped" }],
      attribution_gaps: [{ category: "deleted_open", status: "unavailable", reason: "fast_mode_skipped" }],
    },
  });
  assert.match(view, /Folders last scanned 5 minutes ago/);
  assert.match(view, /Incomplete storage checks/);
  assert.match(view, /The quick snapshot skips Docker inventory/);
  assert.match(view, /Deleted files still open: skipped in the quick snapshot/);
});
