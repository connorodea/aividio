import test from "node:test";
import assert from "node:assert/strict";
import { StudioApi, StudioApiError, isTerminal } from "../src/api/client.ts";

const id = "12345678-1234-4123-8123-123456789abc";
const key = "vs_test_not_a_real_key";
const origin = "https://studio.example";
const job = {
  id, topic: "How tides work", template: "bold", status: "queued",
  stage: null, progress: 0, created_at: "2026-11-26T20:00:00Z",
};
const json = (data, status = 200, headers = {}) =>
  new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json", ...headers } });
const api = (fetchImpl, options = {}) => new StudioApi({
  baseUrl: origin, getApiKey: () => key, fetchImpl, ...options,
});

test("origin restrictions prevent cleartext, embedded credentials and path confusion", () => {
  for (const baseUrl of ["http://studio.example", "https://a:b@studio.example",
    "https://studio.example/path", "https://studio.example?x=1", "https://studio.example/#x"]) {
    assert.throws(() => api(async () => json(job), { baseUrl }));
  }
  assert.throws(() => api(async () => json(job), { baseUrl: "http://localhost:8080" }));
  assert.throws(() => api(async () => json(job), {
    baseUrl: "http://studio.example", allowInsecureLoopback: true,
  }));
  assert.equal(api(async () => json(job), {
    baseUrl: "http://localhost:8080", allowInsecureLoopback: true,
  }).origin, "http://localhost:8080");
});

test("create uses tenant auth, caller-stable idempotency and stock default", async () => {
  const calls = [];
  const client = api(async (url, init) => {
    calls.push({ url, init });
    return json(job, 202);
  });
  const input = { topic: " How tides work ", template: "bold" };
  assert.deepEqual(await client.createTopicJob(input, "stable-key"), job);
  await client.createTopicJob(input, "stable-key");
  assert.equal(calls.length, 2);
  for (const { url, init } of calls) {
    assert.equal(url, origin + "/v1/jobs");
    assert.equal(init.method, "POST");
    assert.equal(init.redirect, "error");
    assert.equal(init.headers.get("Authorization"), "Bearer " + key);
    assert.equal(init.headers.get("Idempotency-Key"), "stable-key");
    assert.deepEqual(JSON.parse(init.body), { topic: "How tides work", template: "bold", visuals: "stock" });
  }
});

test("AI media is opt-in; invalid topic and key never reach transport", async () => {
  let calls = 0;
  const client = api(async (_, init) => {
    calls++;
    assert.equal(JSON.parse(init.body).visuals, "ai");
    return json(job);
  });
  await assert.rejects(client.createTopicJob({ topic: "x" }, "key"));
  await assert.rejects(client.createTopicJob({ topic: "good topic" }, "bad\nkey"));
  await assert.rejects(client.createTopicJob({ topic: "good topic" }, "x".repeat(129)));
  assert.equal(calls, 0);
  await client.createTopicJob({ topic: "good topic", visuals: "ai" }, "valid");
  assert.equal(calls, 1);
});

test("job lookup, list and cancellation use documented paths and methods", async () => {
  const calls = [];
  const client = api(async (url, init) => {
    calls.push([url, init.method ?? "GET"]);
    return json(url.includes("?") ? [job] : job);
  });
  await client.getJob(id);
  assert.deepEqual(await client.listJobs({ limit: 10, before: job.created_at }), [job]);
  await client.cancelJob(id);
  assert.deepEqual(calls, [
    [origin + "/v1/jobs/" + id, "GET"],
    [origin + "/v1/jobs?limit=10&before=2026-11-26T20%3A00%3A00Z", "GET"],
    [origin + "/v1/jobs/" + id + "/cancel", "POST"],
  ]);
  await assert.rejects(client.getJob("../account"));
  await assert.rejects(client.listJobs({ limit: 101 }));
  assert.equal(calls.length, 3);
});

test("absent or malformed credentials fail closed without a network call", async () => {
  for (const candidate of [null, "", "bad\nkey", "bad key"]) {
    const client = api(async () => assert.fail("must not fetch"), { getApiKey: () => candidate });
    await assert.rejects(client.getJob(id), { kind: "auth" });
  }
});

test("status errors are classified without leaking response or automatic retry", async () => {
  for (const [status, expected] of [[401, "auth"], [404, "not_found"], [409, "conflict"],
    [422, "validation"], [429, "rate_limit"], [503, "server"]]) {
    let calls = 0;
    const client = api(async () => {
      calls++;
      return json({ detail: "untrusted " + key }, status, { "Retry-After": "30" });
    });
    await assert.rejects(client.getJob(id), (error) => {
      assert.ok(error instanceof StudioApiError);
      assert.equal(error.kind, expected);
      assert.equal(error.status, status);
      assert.equal(error.retryAfterSeconds, 30);
      assert.ok(!String(error).includes(key));
      return true;
    });
    assert.equal(calls, 1);
  }
  await assert.rejects(api(async () => json({ detail: "monthly render quota exceeded" }, 429))
    .getJob(id), { kind: "quota", retryAfterSeconds: null });
});

test("invalid success payloads and malformed JSON fail closed", async () => {
  for (const raw of [null, [], { ...job, status: "done" }, { ...job, progress: "0" }]) {
    await assert.rejects(api(async () => json(raw)).getJob(id), { kind: "protocol" });
  }
  await assert.rejects(api(async () => new Response("not json")).getJob(id), { kind: "protocol" });
  await assert.rejects(api(async () => json(job)).listJobs(), { kind: "protocol" });
});

test("aborts and transport exceptions produce sanitized errors", async () => {
  const abort = new AbortController();
  abort.abort();
  await assert.rejects(api(async () => assert.fail("must not fetch"))
    .getJob(id, abort.signal), { kind: "cancelled" });
  await assert.rejects(api(async () => { throw new Error(key); }).getJob(id), {
    kind: "network", message: "Video Studio API: network",
  });
});

test("redirected response is rejected", async () => {
  const response = json(job);
  Object.defineProperty(response, "redirected", { value: true });
  await assert.rejects(api(async () => response).getJob(id), { kind: "protocol" });
});

test("signed artifact links stay on the configured origin and media route", async () => {
  const client = api(async () => json({ expires_in: 300, files: {
    "output.mp4": "/v1/media/opaque-token", "captions.srt": origin + "/v1/media/another-token",
  } }));
  const links = await client.getJobFiles(id);
  assert.equal(links.expires_in, 300);
  assert.equal(links.files["output.mp4"], origin + "/v1/media/opaque-token");
  for (const link of ["https://evil.example/v1/media/token", "//evil.example/v1/media/token",
    "/v1/account", "https://a:b@studio.example/v1/media/token", "/v1/media/token#fragment"]) {
    await assert.rejects(api(async () => json({
      expires_in: 300, files: { "output.mp4": link },
    })).getJobFiles(id), { kind: "protocol" });
  }
});

test("terminal states are explicit", () => {
  for (const status of ["succeeded", "failed", "cancelled"]) assert.equal(isTerminal(status), true);
  for (const status of ["queued", "running"]) assert.equal(isTerminal(status), false);
});
