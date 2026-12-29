import assert from "node:assert/strict";
import { test } from "node:test";

import { DEFAULT_ALLOWED_PATHS, MAX_BODY_BYTES, handle, upstreamOrigin, type FetchLike } from "../src/relay.ts";

const ENV = { UPSTREAM_URL: "https://api.example.test" };
const PATH = DEFAULT_ALLOWED_PATHS[0];

interface Call {
  url: string;
  init: RequestInit;
}

function recorder(response: () => Response | Promise<Response>): { calls: Call[]; fetch: FetchLike } {
  const calls: Call[] = [];
  return {
    calls,
    fetch: async (url, init) => {
      calls.push({ url, init });
      return response();
    },
  };
}

function post(path: string, body: BodyInit, headers: Record<string, string> = {}): Request {
  return new Request(`https://relay.telnyxcompute.test${path}`, { method: "POST", body, headers });
}

test("health answers without calling upstream", async () => {
  const r = recorder(() => new Response("x"));
  const res = await handle(new Request("https://relay.test/health/liveness"), ENV, r.fetch);
  assert.equal(res.status, 200);
  assert.equal(r.calls.length, 0);
});

test("forwards the body byte for byte and keeps the signature header", async () => {
  const r = recorder(() => new Response('{"ok":true}', { status: 200, headers: { "content-type": "application/json" } }));
  // Odd spacing and a non-ASCII byte: a parse and re-encode step would change these bytes.
  const raw = new TextEncoder().encode('{ "event":"call.inbound",\n  "name":"Zoë" }');
  const res = await handle(post(`${PATH}?v=1`, raw, { "x-fish-webhook-signature": "t=1,v1=abc", "content-type": "application/json" }), ENV, r.fetch);

  assert.equal(res.status, 200);
  assert.equal(await res.text(), '{"ok":true}');
  assert.equal(r.calls.length, 1);
  assert.equal(r.calls[0].url, `https://api.example.test${PATH}?v=1`);
  assert.deepEqual(new Uint8Array(r.calls[0].init.body as ArrayBuffer), raw);
  const sent = r.calls[0].init.headers as Headers;
  assert.equal(sent.get("x-fish-webhook-signature"), "t=1,v1=abc");
  assert.equal(r.calls[0].init.redirect, "manual");
});

test("always marks the call as proxied and drops caller-supplied proxy headers and cookies", async () => {
  const r = recorder(() => new Response("{}"));
  await handle(post(PATH, "{}", { "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "localhost", cookie: "vs_preview_session=1", host: "localhost" }), ENV, r.fetch);
  const sent = r.calls[0].init.headers as Headers;
  assert.equal(sent.get("x-forwarded-for"), "telnyx-edge");
  assert.equal(sent.get("x-forwarded-host"), "relay.telnyxcompute.test");
  assert.equal(sent.get("x-forwarded-proto"), "https");
  assert.equal(sent.get("cookie"), null);
});

test("refuses a path that is not on the allow list", async () => {
  const r = recorder(() => new Response("{}"));
  for (const path of ["/v1/jobs", "/v1/fish-agent/config", `${PATH}/../../jobs`, "/"]) {
    const res = await handle(post(path, "{}"), ENV, r.fetch);
    assert.equal(res.status, 404, path);
  }
  assert.equal(r.calls.length, 0);
});

test("ALLOWED_PATHS replaces the default list", async () => {
  const r = recorder(() => new Response("{}"));
  const env = { ...ENV, ALLOWED_PATHS: "/v1/hooks/a, /v1/hooks/b" };
  assert.equal((await handle(post("/v1/hooks/b", "{}"), env, r.fetch)).status, 200);
  assert.equal((await handle(post(PATH, "{}"), env, r.fetch)).status, 404);
});

test("refuses GET on a relayed path", async () => {
  const r = recorder(() => new Response("{}"));
  const res = await handle(new Request(`https://relay.test${PATH}`), ENV, r.fetch);
  assert.equal(res.status, 405);
  assert.equal(r.calls.length, 0);
});

test("refuses to run with a missing, plain-http or credentialed upstream", async () => {
  const r = recorder(() => new Response("{}"));
  for (const bad of [undefined, "", "http://api.example.test", "https://user:pw@api.example.test", "not a url"]) {
    const res = await handle(post(PATH, "{}"), { UPSTREAM_URL: bad }, r.fetch);
    assert.equal(res.status, 503, String(bad));
  }
  assert.equal(r.calls.length, 0);
  assert.equal(upstreamOrigin({ UPSTREAM_URL: "https://api.example.test/base/" }), "https://api.example.test/base");
});

test("refuses a body over the limit", async () => {
  const r = recorder(() => new Response("{}"));
  const res = await handle(post(PATH, new Uint8Array(MAX_BODY_BYTES + 1)), ENV, r.fetch);
  assert.equal(res.status, 413);
  assert.equal(r.calls.length, 0);
});

test("passes an upstream error status through unchanged", async () => {
  const r = recorder(() => new Response('{"detail":"bad signature"}', { status: 401, headers: { "content-type": "application/json" } }));
  const res = await handle(post(PATH, "{}"), ENV, r.fetch);
  assert.equal(res.status, 401);
  assert.equal(await res.text(), '{"detail":"bad signature"}');
});

test("does not follow an upstream redirect", async () => {
  const r = recorder(() => new Response(null, { status: 302, headers: { location: "https://evil.test/" } }));
  const res = await handle(post(PATH, "{}"), ENV, r.fetch);
  assert.equal(res.status, 502);
  assert.equal(res.headers.get("location"), null);
});

test("answers 502 when upstream is not reachable", async () => {
  const res = await handle(post(PATH, "{}"), ENV, async () => {
    throw new TypeError("fetch failed");
  });
  assert.equal(res.status, 502);
});

test("answers 504 when upstream is slower than the timeout", async () => {
  const slow: FetchLike = (_url, init) =>
    new Promise((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
    });
  const res = await handle(post(PATH, "{}"), { ...ENV, UPSTREAM_TIMEOUT_MS: "20" }, slow);
  assert.equal(res.status, 504);
});
