import { test } from "node:test";
import assert from "node:assert/strict";
import { postSignIn } from "../src/api.ts";
import {
  stackSignInAction,
  signInPendingPage,
  advancePendingPage,
  primarySignInHost,
  preconnectSignIn,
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
  assert.match(html, /onclick="sb\.signInStack\(this\)"/);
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
  assert.doesNotMatch(html, /onclick=|https?:/i);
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
  assert.match(html, /onpointerenter="sb\.preconnectSignIn\(this\)"/);
  assert.match(html, /onfocus="sb\.preconnectSignIn\(this\)"/);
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
