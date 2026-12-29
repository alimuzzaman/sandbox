import { test } from "node:test";
import assert from "node:assert/strict";
import { folderScan,
  applyLabel, timeLeft, lifetimeLabel, reapLabel, expiryTone, showBulkActions, hostedCountText,
  humanReason, compareLifetimes, CPU_LABEL, CPU_TITLE, type LifetimeLike,
  cleanupDueCount, snapshotLabel, navOrder, storageEvidenceNotes,
} from "../src/ui/hostlabels.ts";

const NOW = 1_800_000_000;

function lifetime(extra: Partial<LifetimeLike> = {}): LifetimeLike {
  return {
    classification: "recorded", reason: null, lifetime: "temporary", owner: "Alice Example",
    expires_at: NOW + 7200, canonical: false, reap_eligible: false, reap_reason: null,
    state: "active", extended_count: 0, ...extra,
  };
}

test("an apply that ran but could not be verified is not called failed", () => {
  assert.deepEqual(applyLabel("unverified", "required_evidence_missing", true),
    { text: "applied · delivery unverified (required evidence missing)", tone: "warn" });
  assert.deepEqual(applyLabel("unverified", null, true), { text: "applied · delivery unverified", tone: "warn" });
  assert.deepEqual(applyLabel("failed", "binding_mismatch", true), { text: "failed (binding mismatch)", tone: "bad" });
  assert.deepEqual(applyLabel("failed", null, true), { text: "failed", tone: "bad" });
  assert.deepEqual(applyLabel("succeeded", null, true), { text: "succeeded", tone: "good" });
  assert.deepEqual(applyLabel("applying", null, true), { text: "applying", tone: "warn" });
});

test("targets applied before tracking say so instead of 'not recorded'", () => {
  assert.deepEqual(applyLabel(null, null, false), { text: "applied before tracking", tone: "quiet" });
  assert.deepEqual(applyLabel(undefined, undefined, false), { text: "applied before tracking", tone: "quiet" });
  assert.deepEqual(applyLabel(null, null, true), { text: "unknown", tone: "quiet" });
});

test("reasons are shown as words and odd input is dropped", () => {
  assert.equal(humanReason("required_evidence_missing"), "required evidence missing");
  assert.equal(humanReason("<b>x</b>"), "");
  assert.equal(humanReason(null), "");
});

test("time left reads naturally both sides of expiry", () => {
  assert.equal(timeLeft(NOW + 2 * 3600 + 5 * 60, NOW), "2 h 5 min left");
  assert.equal(timeLeft(NOW + 3 * 86400 + 3600, NOW), "3 d 1 h left");
  assert.equal(timeLeft(NOW + 30, NOW), "under a minute left");
  assert.equal(timeLeft(NOW - 3600, NOW), "expired 1 h ago");
  assert.equal(timeLeft(null, NOW), "");
});

test("expiry tone flags expired and near-expiry copies", () => {
  assert.equal(expiryTone(lifetime({ expires_at: NOW - 1 }), NOW), "bad");
  assert.equal(expiryTone(lifetime({ reap_eligible: true, reap_reason: "merged", expires_at: NOW + 99999 }), NOW), "bad");
  assert.equal(expiryTone(lifetime({ expires_at: NOW + 3600 }), NOW), "warn");
  assert.equal(expiryTone(lifetime({ expires_at: NOW + 3 * 86400 }), NOW), "quiet");
  assert.equal(expiryTone(lifetime({ lifetime: "hosted", expires_at: null }), NOW), "quiet");
});

test("lifetime labels: unclassified is protected, unknown is not guessed", () => {
  assert.equal(lifetimeLabel(lifetime()), "temporary");
  assert.equal(lifetimeLabel(lifetime({ lifetime: "hosted", canonical: true })), "hosted · main copy");
  assert.equal(lifetimeLabel(lifetime({ classification: "unclassified", reason: "invalid", lifetime: null })),
    "unclassified, protected");
  assert.equal(lifetimeLabel(lifetime({ classification: "unclassified", reason: "no_record", lifetime: null })),
    "unclassified, protected");
  assert.equal(lifetimeLabel(lifetime({ classification: "unknown", reason: "loading", lifetime: null })), "lifetime loading…");
  assert.equal(lifetimeLabel(lifetime({ classification: "unknown", reason: "unavailable", lifetime: null })), "lifetime unknown");
  assert.equal(lifetimeLabel(undefined), "lifetime unknown");
});

test("reap labels never call an unclassified or unknown row reapable", () => {
  assert.equal(reapLabel(lifetime({ reap_eligible: true, reap_reason: "expired" })), "Ready to clean up (expired)");
  assert.equal(reapLabel(lifetime()), "Active");
  assert.equal(reapLabel(lifetime({ classification: "unclassified", reason: "invalid", lifetime: null, reap_eligible: true })),
    "Protected");
  assert.equal(reapLabel(lifetime({ classification: "unknown", reason: "loading", lifetime: null, reap_eligible: true })),
    "Unknown");
  assert.equal(reapLabel(undefined), "Unknown");
});

test("bulk instance actions only with dev instances; hosted count text", () => {
  assert.equal(showBulkActions(0), false);
  assert.equal(showBulkActions(2), true);
  assert.equal(hostedCountText(7, 6), "7 hosted apps · 6 running");
  assert.equal(hostedCountText(1, 0), "1 hosted app · 0 running");
  assert.equal(hostedCountText(0, 0), "");
  assert.equal(hostedCountText(null, null), "");
});

test("CPU is labelled a point-in-time sample", () => {
  assert.match(CPU_LABEL, /sample/i);
  assert.match(CPU_TITLE, /point-in-time/i);
});

test("host page rows sort temporary copies near expiry first", () => {
  const rows = [
    lifetime({ classification: "unclassified", reason: "no_record", lifetime: null, expires_at: null }),
    lifetime({ lifetime: "permanent", expires_at: null }),
    lifetime({ expires_at: NOW + 9000, owner: "Bob" }),
    lifetime({ lifetime: "hosted", canonical: true, expires_at: null }),
    lifetime({ expires_at: NOW + 60 }),
    lifetime({ reap_eligible: true, reap_reason: "merged", expires_at: NOW + 99999 }),
  ];
  const order = [...rows].sort(compareLifetimes).map(row => `${row.lifetime}:${row.expires_at ?? "-"}`);
  assert.deepEqual(order, [`temporary:${NOW + 99999}`, `temporary:${NOW + 60}`, `temporary:${NOW + 9000}`,
    "hosted:-", "permanent:-", "null:-"]);
});

test("plain snapshot words replace evidence jargon", () => {
  assert.equal(snapshotLabel("complete", "fast"), "Quick snapshot");
  assert.equal(snapshotLabel("partial", "fast"), "Quick snapshot · some values unknown");
  assert.equal(snapshotLabel("complete", "deep"), "Full scan");
  assert.equal(snapshotLabel("unavailable", "fast"), "Snapshot unavailable");
  assert.equal(snapshotLabel(undefined, undefined), "Snapshot unavailable");
});

test("cleanup-due count covers reap-eligible and reaping records only", () => {
  assert.equal(cleanupDueCount([
    lifetime({ reap_eligible: true, reap_reason: "expired" }),
    lifetime({ state: "reaping" }),
    lifetime(),
    lifetime({ classification: "unclassified", reason: "invalid", lifetime: null, reap_eligible: true }),
  ]), 2);
});

test("a server leads its navigation with stacks and sites", () => {
  assert.deepEqual(navOrder(true), ["hosting", "overview", "runs", "instances", "usage", "settings"]);
  assert.deepEqual(navOrder(false), ["overview", "instances", "hosting", "runs", "usage", "settings"]);
});

test("a folder scan counts only when it finished within two days", () => {
  const now = Date.parse("2026-12-13T12:00:00Z");
  assert.deepEqual(folderScan({ complete: true, age_seconds: 3 * 3600 }, null, now),
    { measured: true, note: "Folders last scanned 3 hours ago." });
  // The case from xspeed-dev: 11 days old and cut short, shown as 125 GiB "not explained".
  const old = folderScan({ complete: false, age_seconds: 948715 }, { running: false }, now);
  assert.equal(old.measured, false);
  assert.match(old.note, /11 days ago, stopped before it finished\. Full rescan starts one/);
  assert.equal(folderScan({ complete: true, age_seconds: 49 * 3600 }, null, now).measured, false);
  assert.equal(folderScan({ complete: true, age_seconds: 47 * 3600 }, null, now).measured, true);
  for (const index of [null, undefined, {}, { complete: true, age_seconds: null }]) {
    const missing = folderScan(index, null, now);
    assert.equal(missing.measured, false);
    assert.match(missing.note, /No folder scan has been saved/);
  }
});

test("a running folder scan says when it started", () => {
  const now = Date.parse("2026-12-13T12:00:00Z");
  assert.match(folderScan(null, { running: true, started_at: "2026-12-13T11:55:00Z" }, now).note,
    /A new scan is running, started 5 minutes ago\.$/);
  assert.match(folderScan(null, { running: true, started_at: null }, now).note, /A new scan is running\.$/);
});

test("a complete folder scan still names incomplete storage checks", () => {
  const notes = storageEvidenceNotes({
    status: "partial", attribution_status: "partial", directory_index: { complete: true },
    category_outcomes: [
      { category: "docker_images", status: "not_measured", reason: "fast_mode_engine_inventory_skipped" },
      { category: "docker_volumes", status: "not_measured", reason: "fast_mode_engine_inventory_skipped" },
      { category: "reclaim_inventory", status: "partial", reason: "container_inventory_unavailable" },
      { category: "job_registry", status: "complete" },
    ],
    attribution_gaps: [{ category: "deleted_open", status: "unavailable", reason: "fast_mode_skipped" }],
  });
  assert.deepEqual(notes, [
    "The quick snapshot skips Docker inventory.",
    "reclaim inventory: partial, container inventory unavailable.",
    "Deleted files still open: skipped in the quick snapshot.",
  ]);
});
