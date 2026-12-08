import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import { runInNewContext } from "node:vm";
import { esc } from "../src/dom.ts";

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
