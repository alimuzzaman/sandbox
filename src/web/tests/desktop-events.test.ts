import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

test("dashboard templates keep dynamic event code out of HTML attributes", () => {
  const root = fileURLToPath(new URL("../src/", import.meta.url));
  for (const path of readdirSync(root, { recursive: true })) {
    if (!path.endsWith(".ts")) continue;
    const source = readFileSync(join(root, path), "utf8");
    assert.doesNotMatch(source, /\son[a-z]+\s*=\s*["']/i, path);
  }
});
