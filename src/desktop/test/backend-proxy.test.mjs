import assert from "node:assert/strict";
import { createServer, request } from "node:http";
import test from "node:test";
import { BACKEND_HANDSHAKE_TIMEOUT_MS, createAuthenticatedProxy, handshakeBackend } from "../dist/backend-proxy.js";

async function listen(handler) {
  const server = createServer(handler);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  return { server, origin: new URL(`http://127.0.0.1:${address.port}/`) };
}

function fetchRaw(url, cookie, { method = "GET", headers = {}, body } = {}) {
  return new Promise((resolve, reject) => {
    const req = request(url, { method, headers: cookie ? { ...headers, Cookie: cookie } : headers }, (response) => {
      const chunks = [];
      response.on("data", (chunk) => chunks.push(chunk));
      response.on("end", () => resolve({ status: response.statusCode, headers: response.headers, body: Buffer.concat(chunks).toString() }));
    });
    req.on("error", reject);
    req.end(body);
  });
}

test("backend handshake validates the bounded protocol shape", async (t) => {
  const backend = await listen((_request, response) => {
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ instances: [{ name: "demo" }], remotes: [] }));
  });
  t.after(() => backend.server.close());
  assert.deepEqual(await handshakeBackend(backend.origin), { protocol: 1, instances: 1, remotes: 0 });
});

test("backend handshake tolerates a healthy delayed response", async (t) => {
  const backend = await listen((_request, response) => {
    setTimeout(() => {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ instances: [], remotes: [] }));
    }, 75);
  });
  t.after(() => backend.server.close());
  assert.ok(BACKEND_HANDSHAKE_TIMEOUT_MS > 7_000);
  assert.deepEqual(await handshakeBackend(backend.origin, 250), { protocol: 1, instances: 0, remotes: 0 });
});

test("backend handshake still rejects a response beyond its bounded timeout", async (t) => {
  const backend = await listen((_request, response) => {
    setTimeout(() => {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ instances: [], remotes: [] }));
    }, 150);
  });
  t.after(() => backend.server.close());
  await assert.rejects(handshakeBackend(backend.origin, 25), { message: "backend_timeout" });
});

test("authenticated proxy rejects anonymous clients and hashes inline CSP", async (t) => {
  const backend = await listen((_request, response) => {
    response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    response.end("<!doctype html><style>body{color:red}</style><button onclick=\"ready()\" style=\"color:red\">Ready</button><script>globalThis.ready=true</script>");
  });
  t.after(() => backend.server.close());
  const proxy = await createAuthenticatedProxy(backend.origin);
  t.after(() => proxy.close());
  assert.equal((await fetchRaw(proxy.origin)).status, 401);
  const response = await fetchRaw(proxy.origin, `${proxy.cookieName}=${proxy.cookieValue}`);
  assert.equal(response.status, 200);
  assert.match(response.headers["content-security-policy"], /sha256-/);
  assert.match(response.headers["content-security-policy"], /script-src-attr 'unsafe-hashes' 'sha256-/);
  assert.doesNotMatch(response.headers["content-security-policy"], /script-src(?:-elem)?[^;]*unsafe-inline/);
});

test("authenticated proxy verifies renderer Origin before forwarding dashboard actions", async (t) => {
  const upstream = [];
  const backend = await listen((request, response) => {
    upstream.push({ method: request.method, host: request.headers.host, origin: request.headers.origin });
    response.writeHead(204).end();
  });
  t.after(() => backend.server.close());
  const proxy = await createAuthenticatedProxy(backend.origin);
  t.after(() => proxy.close());
  const cookie = `${proxy.cookieName}=${proxy.cookieValue}`;
  const shareUrl = new URL("/api/hosting/share", proxy.origin);
  const post = { method: "POST", body: '{"action":"create","entry":"mail"}' };

  const accepted = await fetchRaw(shareUrl, cookie, { ...post, headers: { Origin: proxy.origin.origin } });
  assert.equal(accepted.status, 204);

  const rejectedHeaders = [
    {},
    { Origin: backend.origin.origin, Host: backend.origin.host },
    { Origin: `${proxy.origin.origin}/` },
    { Origin: "null" },
    { Origin: [proxy.origin.origin, proxy.origin.origin] },
  ];
  for (const headers of rejectedHeaders) {
    const refused = await fetchRaw(shareUrl, cookie, { ...post, headers });
    assert.equal(refused.status, 403, JSON.stringify(headers));
    assert.deepEqual(JSON.parse(refused.body), { error: "forbidden_origin" });
  }

  const foreignRead = await fetchRaw(proxy.origin, cookie, { headers: { Origin: backend.origin.origin } });
  assert.equal(foreignRead.status, 403);
  for (const method of ["GET", "HEAD"]) {
    assert.equal((await fetchRaw(proxy.origin, cookie, { method })).status, 204);
  }
  assert.deepEqual(upstream, [
    { method: "POST", host: backend.origin.host, origin: backend.origin.origin },
    { method: "GET", host: backend.origin.host, origin: undefined },
    { method: "HEAD", host: backend.origin.host, origin: undefined },
  ]);
});
