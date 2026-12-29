import { test } from "node:test";
import assert from "node:assert/strict";
import { parse, hostContext, remotePath, navigate } from "../src/router.ts";
import { routeLoads } from "../src/ui/refresh-policy.ts";

test("storage deep links load inventory for the selected host", () => {
  const route = parse(remotePath("build host") + "/storage");
  assert.deepEqual(route, { page: "storage", name: "build host" });
  assert.deepEqual(hostContext(route), { kind: "remote", name: "build host" });
  assert.deepEqual(routeLoads(route), { inventory: true, usage: false, hosting: false });
});

test("runs uses its own bounded job API", () => {
  const route = parse("/runs/");
  assert.deepEqual(route, { page: "runs" });
  assert.deepEqual(routeLoads(route), { inventory: false, usage: false, hosting: false });
});

test("primary navigation clears a selected run or hosted site", () => {
  const saved: string[] = [];
  try {
    Object.assign(globalThis, { history: { pushState: (_: unknown, _title: string, path: string) => saved.push(path) } });
    for (const pathname of ["/runs", "/hosting", "/settings"]) {
      Object.assign(globalThis, { location: { pathname, search: pathname === "/runs" ? "?remote=box" : "",
        hash: pathname === "/hosting" ? "#selected" : "" } });
      navigate(pathname);
    }
    assert.deepEqual(saved, ["/runs", "/hosting"]);
    assert.deepEqual(parse("/settings"), { page: "settings" });
  } finally {
    Reflect.deleteProperty(globalThis, "history");
    Reflect.deleteProperty(globalThis, "location");
  }
});
