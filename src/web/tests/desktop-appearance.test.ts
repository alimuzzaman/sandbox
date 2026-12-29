import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const desktopSource = new URL("../../desktop-rust/src/", import.meta.url);
const bridge = readFileSync(new URL("bridge.js", desktopSource), "utf8");
const transport = readFileSync(new URL("transport.js", desktopSource), "utf8")
  .replace("__INVOKE_KEY__", '"test-invoke-key"');
const recovery = { protocol: "tauri:", host: "localhost", pathname: "/recovery.html" };
const origin = "http://127.0.0.1:54321";
const bootstrap = "/__sandbox_desktop/connect";
const key = "a".repeat(43);

test("appearance is exposed only in the top-level dashboard", () => {
  const calls: unknown[] = [];
  const install = (location: URL, framed: boolean) => {
    const window = {
      location,
      top: {} as object,
      __TAURI_INTERNALS__: {
        invoke: (command: string, data: unknown) => { calls.push([command, data]); },
      },
      sandboxDesktop: undefined as undefined | {
        appearance?: { read(): void; write(name: string, value: string): void };
        retryBackend?: () => void;
      },
    };
    if (!framed) window.top = window;
    runInNewContext(bridge, { window })(recovery, origin, key, bootstrap, "darwin");
    return window.sandboxDesktop;
  };
  for (const url of [origin + bootstrap, "http://127.0.0.1:54322/settings"]) {
    assert.equal(install(new URL(url), false), undefined);
  }
  assert.equal(install(new URL(origin + "/settings"), true), undefined);
  const recoveryBridge = install(new URL("tauri://localhost/recovery.html"), false);
  assert.equal(typeof recoveryBridge?.retryBackend, "function");
  assert.equal(recoveryBridge?.appearance, undefined);
  const appearance = install(new URL(origin + "/settings"), false)?.appearance;
  assert.ok(appearance);
  assert.ok(Object.isFrozen(appearance));
  appearance.read();
  appearance.write("color", "dark");
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ["desktop_appearance", { key, change: null }],
    ["desktop_appearance", { key, change: { name: "color", value: "dark" } }],
  ]);
});

test("transport forwards only bounded appearance data through native IPC", () => {
  const messages: string[] = [];
  const rejected: string[] = [];
  const internals = {
    postMessage: (_message: unknown) => {},
    runCallback: (_callback: number, error: string) => { rejected.push(error); },
  };
  const window = {
    top: {} as object,
    __TAURI_INTERNALS__: internals,
    ipc: { postMessage: (message: string) => { messages.push(message); } },
  };
  window.top = window;
  runInNewContext(transport, { window });
  const post = (payload: unknown, cmd = "desktop_appearance") =>
    internals.postMessage({ cmd, callback: 1, error: 2, payload });
  post({ key, path: "/ignored", change: { name: "layout", value: "native" } });
  post({ key });
  post({ key, change: { name: "path", value: "auto" } });
  post({ key, change: { name: "color", value: "x".repeat(15) } });
  post({ key, change: { name: "color", value: "dark", path: "/invalid" } });
  post({ key: "wrong", change: { name: "color", value: "dark" } });
  post({ key }, "plugin:fs|read_text_file");
  assert.deepEqual(messages.map(message => JSON.parse(message).payload), [
    { key, change: { name: "layout", value: "native" } },
    { key },
  ]);
  assert.equal(rejected.length, 5);
});
