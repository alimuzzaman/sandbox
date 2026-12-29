import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import { postSignIn } from "../src/api.ts";
import {
  stackSignInAction,
  signInPendingPage,
  advancePendingPage,
  primarySignInHost,
  preconnectSignIn,
  signInStack,
} from "../src/ui/stack-signin.ts";

test("postSignIn accepts both 43-char pool tokens and 87-char signed v2 tokens", async () => {
  const prevFetch = globalThis.fetch;
  const expiresAt = Math.floor(Date.now() / 1000) + 600;
  for (const token of ["a".repeat(43), "B".repeat(87)]) {
    globalThis.fetch = (async () => new Response(JSON.stringify({
      ok: true,
      url: `https://wp.example.test/?sandbox_autologin=1#${token}`,
      expires_at: expiresAt,
      one_time: true,
      user: "admin",
    }), { status: 200 })) as typeof fetch;
    const result = await postSignIn({ remote: "xspeed-dev", stack: "demo" });
    assert.equal(result.ok, true);
    if (result.ok) {
      assert.equal(result.url, `https://wp.example.test/?sandbox_autologin=1#${token}`);
    }
  }
  globalThis.fetch = (async () => new Response(JSON.stringify({
    ok: true,
    url: `https://wp.example.test/?sandbox_autologin=1#${"x".repeat(50)}`,
    expires_at: expiresAt,
    one_time: true,
    user: "admin",
  }), { status: 200 })) as typeof fetch;
  try {
    const rejected = await postSignIn({ remote: "xspeed-dev", stack: "demo" });
    assert.equal(rejected.ok, false);
  } finally {
    globalThis.fetch = prevFetch;
  }
});

test("available stack access renders one safe one-time WordPress admin action", () => {
  const html = stackSignInAction({
    remote: "remote&one", slug: "demo<stack>",
    page_access: { sign_in: { available: true, code: "sign_in_available", message: "Sign in to WordPress admin" } },
  });

  assert.match(html, /WordPress admin/);
  assert.match(html, /fresh one-time login/i);
  assert.match(html, /data-remote="remote&amp;one"/);
  assert.match(html, /data-stack="demo&lt;stack&gt;"/);
  assert.match(html, /<button[^>]*\bdata-signin\b/);
  assert.doesNotMatch(html, /https?:|autologin|login_url/i);
});

test("unavailable stack access renders disabled guidance without a login URL", () => {
  const html = stackSignInAction({
    remote: "remote", slug: "demo",
    page_access: { sign_in: { available: false, code: "sign_in_not_declared", message: "Declare WordPress autologin and reapply." } },
  });

  assert.match(html, /<button[^>]*disabled/);
  assert.match(html, /WordPress admin/);
  assert.match(html, /Declare WordPress autologin and reapply\./);
  assert.doesNotMatch(html, /data-signin|https?:/i);
});

test("unknown stack access remains visibly disabled with refresh guidance", () => {
  const html = stackSignInAction({ remote: "remote", slug: "demo" });

  assert.match(html, /<button[^>]*disabled/);
  assert.match(html, /Refresh this stack page on its controller/);
});

test("signInPendingPage renders a safe escaped loading page for the pending tab", () => {
  const html = signInPendingPage("demo<stack>");

  assert.match(html, /Opening WordPress admin for demo&lt;stack&gt;/);
  assert.match(html, /Preparing a one-time login link\./);
  assert.match(html, /id="sb-step-1"[^>]*data-state="active"/);
  assert.match(html, /id="sb-step-2"[^>]*data-state="pending"/);
  assert.match(html, /id="sb-step-3"[^>]*data-state="pending"/);
  assert.match(html, /id="sb-note"/);
  assert.doesNotMatch(html, /<script|https?:|autologin|login_url/i);
});

test("available stack access attaches sanitized preconnect attributes without exposing URLs", () => {
  const html = stackSignInAction({
    remote: "remote",
    slug: "demo",
    page_access: { sign_in: { available: true, code: "sign_in_available", message: "Sign in to WordPress admin" } },
    servers: [
      { hostname: "Secondary.Example.Test", primary: false },
      { hostname: "App.Example.Test.", primary: true },
    ],
  });

  assert.match(html, /data-host="app\.example\.test"/);
  assert.doesNotMatch(html, /https?:|autologin|login_url/i);
  assert.equal(primarySignInHost({ servers: [{ hostname: "bad/host", primary: true }] }), null);
});

test("advancePendingPage and preconnectSignIn update progress and append deduplicated head links", () => {
  const attrs = new Map<string, Map<string, string>>();
  const makeNode = (id: string) => ({
    textContent: "",
    setAttribute(name: string, value: string) {
      if (!attrs.has(id)) attrs.set(id, new Map());
      attrs.get(id)!.set(name, value);
    },
  });
  const step1 = makeNode("sb-step-1");
  const step2 = makeNode("sb-step-2");
  const note = makeNode("sb-note");
  const doc = {
    getElementById(id: string) {
      return id === "sb-step-1" ? step1 : id === "sb-step-2" ? step2 : id === "sb-note" ? note : null;
    },
  } as unknown as Document;

  advancePendingPage(doc, "editor");
  assert.equal(attrs.get("sb-step-1")?.get("data-state"), "done");
  assert.equal(attrs.get("sb-step-2")?.get("data-state"), "active");
  assert.equal(note.textContent, "One-time sign-in ready for editor. Signing into WordPress…");

  const appended: Array<{ rel: string; href: string }> = [];
  const prevDoc = globalThis.document;
  globalThis.document = {
    head: { appendChild: (el: { rel: string; href: string }) => { appended.push(el); return el; } },
    createElement: () => ({ rel: "", href: "" }),
  } as unknown as Document;
  try {
    const btn = { dataset: { host: "wp-fast.example.test" } } as unknown as HTMLButtonElement;
    preconnectSignIn(btn);
    preconnectSignIn(btn);
  } finally {
    globalThis.document = prevDoc;
  }
  assert.deepEqual(appended, [
    { rel: "preconnect", href: "https://wp-fast.example.test" },
    { rel: "dns-prefetch", href: "https://wp-fast.example.test" },
  ]);
});

function stubSignInGlobals(t: TestContext, window: object, document: object): void {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  globalThis.window = window as Window & typeof globalThis;
  globalThis.document = document as Document;
  t.after(() => {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
  });
}

const testSignInUrl = `https://wp.example.test/?sandbox_autologin=1#${"a".repeat(43)}`;
const signInResponse = (url: string) => new Response(JSON.stringify({
  ok: true, url, expires_at: Math.floor(Date.now() / 1000) + 600, one_time: true, user: "editor",
}));
const signInButton = () => ({
  disabled: false, dataset: { remote: "controller", stack: "demo" }, textContent: "WordPress admin",
}) as unknown as HTMLButtonElement;

test("desktop sign-in exposes the validated link in a dismissible dialog without opening a popup", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const link = Object.assign(new EventTarget(), { href: "" });
  const dialog = Object.assign(new EventTarget(), {
    querySelector: () => link,
    setAttribute: () => {},
    showModal: t.mock.fn(),
    remove: t.mock.fn(),
    close() { this.dispatchEvent(new Event("close")); },
  });
  const append = t.mock.fn();
  const showToast = t.mock.fn();
  const open = t.mock.fn();
  stubSignInGlobals(t, { sandboxDesktop: {}, open }, {
    createElement: (tag: string) => tag === "dialog" ? dialog : {},
    body: { append },
    getElementById: () => ({ appendChild: showToast }),
    querySelectorAll: () => [],
  });
  let url = testSignInUrl.replace("https:", "http:");
  t.mock.method(globalThis, "fetch", async (path: string, options: RequestInit) => {
    assert.equal(path, "/api/hosting/sign-in");
    assert.deepEqual(JSON.parse(options.body as string), { remote: "controller", stack: "demo" });
    return signInResponse(url);
  });
  const button = signInButton();
  await signInStack(button);
  assert.equal(append.mock.callCount(), 0);
  assert.equal(showToast.mock.callCount(), 1);
  assert.equal(link.href, "");

  url = testSignInUrl;
  await signInStack(button);
  assert.equal(open.mock.callCount(), 0);
  assert.equal(link.href, testSignInUrl);
  assert.equal(append.mock.callCount(), 1);
  assert.equal(dialog.showModal.mock.callCount(), 1);
  assert.equal(button.disabled, false);
  link.dispatchEvent(new Event("click"));
  t.mock.timers.tick(0);
  assert.equal(dialog.remove.mock.callCount(), 1);
});

test("browser sign-in reserves the progress tab before requesting and sends it to the validated URL", async t => {
  const pendingDocument = { open() {}, write: t.mock.fn(), close() {}, getElementById: () => null };
  const tab = { document: pendingDocument, opener: {}, location: { replace: t.mock.fn() } };
  const open = t.mock.fn(() => tab);
  stubSignInGlobals(t, { open }, { querySelectorAll: () => [] });
  t.mock.method(globalThis, "fetch", async () => {
    assert.deepEqual(open.mock.calls[0]?.arguments, ["about:blank", "_blank"]);
    assert.match(String(pendingDocument.write.mock.calls[0]?.arguments[0]), /Opening WordPress admin for demo/);
    assert.equal(tab.opener, null);
    return signInResponse(testSignInUrl);
  });
  await signInStack(signInButton());
  assert.deepEqual(tab.location.replace.mock.calls[0]?.arguments, [testSignInUrl]);
});
