import { expect, test, type Page } from "@playwright/test";
import { execFile } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

// "Voicebox on this computer" (VS-11-006): the browser calls a Voicebox on 127.0.0.1, uploads the speech and the job
// narrates with it. A fake Voicebox runs inside this test on 127.0.0.1 and speaks with espeak-ng, so Whisper can time
// the captions. Needs the API + worker (with the asr extra) + dashboard running, E2E_API_KEY, and espeak-ng.
// E2E_LOCAL_VOICEBOX_URL: also run the full flow against a real Voicebox started with
//   VOICEBOX_CORS_ORIGINS=<dashboard origin>. E2E_EVIDENCE_DIR: write the finished job id and the voiceover there.
const apiKey = process.env.E2E_API_KEY ?? "";
const realUrl = process.env.E2E_LOCAL_VOICEBOX_URL ?? "";
const evidenceDir = process.env.E2E_EVIDENCE_DIR ?? "";

test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");
test.describe.configure({ mode: "serial" });

type Fake = { url: string; server: Server; lastAudio: string | null; texts: string[] };

function espeak(text: string, out: string): Promise<void> {
  return new Promise((resolve, reject) =>
    execFile("espeak-ng", ["-s", "165", "-w", out, text], (err) => (err ? reject(err) : resolve())),
  );
}

/** A Voicebox with the REST contract the dashboard uses. `cors` false: no CORS headers (the browser blocks it).
 * `html`: another program on the port. */
async function startFake(origin: string, opts: { cors?: boolean; html?: boolean } = {}): Promise<Fake> {
  const dir = mkdtempSync(join(process.env.TMPDIR || tmpdir(), "fake-voicebox-"));
  const gens = new Map<string, { status: string; file: string; error?: string }>();
  const fake: Fake = { url: "", server: null as unknown as Server, lastAudio: null, texts: [] };
  let n = 0;
  const send = (res: ServerResponse, status: number, body: unknown, type = "application/json") => {
    res.writeHead(status, { "Content-Type": type });
    res.end(typeof body === "string" || body instanceof Buffer ? body : JSON.stringify(body));
  };
  const handler = async (req: IncomingMessage, res: ServerResponse) => {
    if (opts.cors !== false && req.headers.origin === origin) {
      res.setHeader("Access-Control-Allow-Origin", origin);
      res.setHeader("Access-Control-Allow-Credentials", "true");
      res.setHeader("Vary", "Origin");
    }
    if (req.method === "OPTIONS") {
      if (opts.cors !== false && req.headers.origin === origin) {
        res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
        res.setHeader("Access-Control-Allow-Headers", req.headers["access-control-request-headers"] ?? "*");
      }
      return send(res, 200, "", "text/plain");
    }
    const path = (req.url ?? "/").split("?")[0];
    if (opts.html) return send(res, 200, "<!doctype html><title>not voicebox</title>", "text/html");
    if (req.method === "GET" && path === "/health") return send(res, 200, { status: "healthy", model_loaded: true });
    if (req.method === "GET" && path === "/profiles") {
      return send(res, 200, [{ id: "fake-morgan", name: "Morgan (fake)", language: "en", voice_type: "preset" }]);
    }
    if (req.method === "POST" && path === "/generate") {
      let raw = "";
      for await (const chunk of req) raw += chunk;
      const body = JSON.parse(raw || "{}");
      if (body.profile_id !== "fake-morgan") return send(res, 404, { detail: "Profile not found" });
      const id = `gen-${++n}`;
      const file = join(dir, `${id}.wav`);
      fake.texts.push(String(body.text));
      gens.set(id, { status: "generating", file });
      espeak(String(body.text), file).then(
        () => gens.set(id, { status: "completed", file }),
        (e) => gens.set(id, { status: "failed", file, error: String(e) }),
      );
      return send(res, 200, { id, profile_id: body.profile_id, status: "generating" });
    }
    const hist = path.match(/^\/history\/([\w-]+)$/);
    if (req.method === "GET" && hist) {
      const g = gens.get(hist[1]);
      return g ? send(res, 200, { id: hist[1], status: g.status, error: g.error ?? null }) : send(res, 404, { detail: "Generation not found" });
    }
    const audio = path.match(/^\/audio\/([\w-]+)$/);
    if (req.method === "GET" && audio) {
      const g = gens.get(audio[1]);
      if (!g || g.status !== "completed") return send(res, 404, { detail: "Audio file not found" });
      fake.lastAudio = g.file;
      return send(res, 200, readFileSync(g.file), "audio/wav");
    }
    return send(res, 404, { detail: "Not Found" });
  };
  fake.server = createServer((req, res) => void handler(req, res));
  await new Promise<void>((r) => fake.server.listen(0, "127.0.0.1", r));
  fake.url = `http://127.0.0.1:${(fake.server.address() as AddressInfo).port}`;
  return fake;
}

async function freePort(): Promise<number> {
  const s = createServer();
  await new Promise<void>((r) => s.listen(0, "127.0.0.1", r));
  const port = (s.address() as AddressInfo).port;
  await new Promise((r) => s.close(r));
  return port;
}

async function login(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

async function testLocal(page: Page, url: string) {
  await page.goto("/settings#integrations");
  await page.getByRole("tab", { name: "On this computer" }).click();
  await page.getByLabel("Local Voicebox address").fill(url);
  await page.getByRole("button", { name: "Save and test" }).click();
  const result = page.getByTestId("local-voicebox-result");
  await expect(result).not.toHaveAttribute("data-kind", "", { timeout: 30_000 });
  return result;
}

let origin = "";
let fake: Fake;
const servers: Server[] = [];

test.beforeAll(async ({ baseURL }) => {
  origin = new URL(baseURL!).origin;
  fake = await startFake(origin);
  servers.push(fake.server);
});

test.afterAll(async () => {
  await Promise.all(servers.map((s) => new Promise((r) => s.close(r))));
});

test.beforeEach(async ({ page }) => {
  await login(page);
});

test("settings: the address is kept in the browser and never sent to the API", async ({ page }) => {
  const apiCalls: string[] = [];
  page.on("request", (r) => {
    if (r.url().startsWith(origin) && /\/api\//.test(r.url())) apiCalls.push(`${r.method()} ${r.url()} ${r.postData() ?? ""}`);
  });
  await page.goto("/settings#integrations");
  await page.getByRole("tab", { name: "On this computer" }).click();
  await expect(page.getByLabel("Local Voicebox address")).toHaveValue("http://127.0.0.1:17493");
  await expect(page.getByTestId("local-voicebox-cors")).toHaveText(`VOICEBOX_CORS_ORIGINS=${origin}`);
  const result = await testLocal(page, fake.url);
  await expect(result).toHaveAttribute("data-kind", "ok");
  await expect(result).toContainText("1 voice now appears in the voice picker");
  await expect(page.getByTestId("local-voicebox-state")).toContainText(fake.url.replace("http://", ""));
  expect(await page.evaluate(() => localStorage.getItem("vs.voicebox.local"))).toBe(fake.url);
  const port = new URL(fake.url).port;
  expect(apiCalls.filter((c) => c.includes(port))).toEqual([]);
  await page.screenshot({ path: evidenceDir ? `${evidenceDir}/settings-local-ok.png` : undefined, fullPage: true });
});

test("settings: CORS blocked, unreachable and not-Voicebox each say what failed", async ({ page }) => {
  const nocors = await startFake(origin, { cors: false });
  const html = await startFake(origin, { html: true });
  servers.push(nocors.server, html.server);

  let result = await testLocal(page, nocors.url);
  await expect(result).toHaveAttribute("data-kind", "cors");
  await expect(result).toContainText("Blocked by CORS");
  await expect(result).toContainText(`VOICEBOX_CORS_ORIGINS=${origin}`);
  await page.screenshot({ path: evidenceDir ? `${evidenceDir}/settings-local-cors.png` : undefined, fullPage: true });

  result = await testLocal(page, `http://127.0.0.1:${await freePort()}`);
  await expect(result).toHaveAttribute("data-kind", "unreachable");
  await expect(result).toContainText("Cannot reach Voicebox");
  await expect(result).toContainText("local network");

  result = await testLocal(page, html.url);
  await expect(result).toHaveAttribute("data-kind", "bad_response");
  await expect(result).toContainText("did not answer like Voicebox");

  result = await testLocal(page, "localhost:17493");
  await expect(result).toHaveAttribute("data-kind", "invalid_url");

  // leave the working fake saved for the next tests
  result = await testLocal(page, fake.url);
  await expect(result).toHaveAttribute("data-kind", "ok");
});

test("create: a medical topic stops at the script step with the reason", async ({ page }) => {
  await testLocal(page, fake.url);
  await page.goto("/");
  await page.getByTestId("settings-tab-voice").click();
  await page.getByTestId("voice-select").selectOption("local:fake-morgan");
  await page.getByLabel("What's your video about?").fill("BPC-157 for tendon healing");
  await page.getByRole("button", { name: "Generate video" }).first().click();
  await expect(page.getByTestId("relay-step-script")).toHaveAttribute("data-state", "failed");
  // The error shows by the Generate button, where the person acted.
  await expect(page.getByRole("region", { name: "Your video" }).getByRole("alert")).toContainText("medical");
  await expect(page.getByTestId("relay-step-speech")).toHaveAttribute("data-state", "pending");
});

async function fullFlow(page: Page, voiceboxUrl: string, voiceValue: RegExp | string, label: string) {
  test.setTimeout(15 * 60_000);
  const result = await testLocal(page, voiceboxUrl);
  await expect(result).toHaveAttribute("data-kind", "ok");
  await page.goto("/");
  await page.getByTestId("settings-tab-voice").click();
  const select = page.getByTestId("voice-select");
  const option = select.locator('optgroup[label="On this computer"] option').first();
  await expect(option).toBeAttached({ timeout: 30_000 });
  const value = (await option.getAttribute("value"))!;
  expect(value).toMatch(voiceValue);
  await select.selectOption(value);
  await expect(page.getByTestId("local-voice-help")).toContainText(new URL(voiceboxUrl).host);
  await expect(page.locator("#speed")).toBeDisabled();
  await page.getByLabel("What's your video about?").fill("How tides actually work");
  await page.getByTestId("settings-tab-motion").click();
  await page.getByTestId("effects").uncheck();
  await page.getByRole("button", { name: "Generate video" }).first().click();

  // The last step navigates to the new job, so "Start the video" is checked by the URL.
  await expect(page.getByTestId("relay-step-script")).toHaveAttribute("data-state", "done", { timeout: 2 * 60_000 });
  await expect(page.getByTestId("relay-step-speech")).not.toHaveAttribute("data-state", "pending");
  await page.screenshot({ path: evidenceDir ? `${evidenceDir}/${label}-progress.png` : undefined, fullPage: true });
  await page.waitForURL(/\/jobs\/[0-9a-f-]{36}$/, { timeout: 10 * 60_000 });
  const jobId = page.url().split("/").pop()!;

  let job: Record<string, unknown> = {};
  for (let i = 0; i < 300; i++) {
    job = await (await page.request.get(`/api/jobs/${jobId}`)).json();
    if (["succeeded", "failed", "cancelled"].includes(String(job.status))) break;
    await page.waitForTimeout(2000);
  }
  expect(job.error ?? null).toBeNull();
  expect(job.status).toBe("succeeded");
  const opts = job.options as Record<string, unknown>;
  expect(typeof opts.voiceover_upload_id).toBe("string");
  expect(opts.voice).toBeUndefined();
  // The form's look choices travel with a relayed job too.
  expect(opts.effects).toBe(false);
  await page.reload();
  await page.screenshot({ path: evidenceDir ? `${evidenceDir}/${label}-job.png` : undefined, fullPage: true });
  return { jobId, uploadId: String(opts.voiceover_upload_id) };
}

test("create: the whole relay with the fake Voicebox ends in a finished video", async ({ page }) => {
  const { jobId, uploadId } = await fullFlow(page, fake.url, "local:fake-morgan", "fake");
  // The script the server wrote is what the browser sent to Voicebox.
  expect(fake.texts.at(-1)).toMatch(/\w+/);
  if (evidenceDir) {
    mkdirSync(evidenceDir, { recursive: true });
    copyFileSync(fake.lastAudio!, `${evidenceDir}/fake-voiceover.wav`);
    writeFileSync(`${evidenceDir}/fake-job.json`, JSON.stringify({ jobId, uploadId, text: fake.texts.at(-1) }, null, 2));
  }
});

test("create: the whole relay with a real Voicebox", async ({ page }) => {
  test.skip(!realUrl, "E2E_LOCAL_VOICEBOX_URL is not set");
  const { jobId, uploadId } = await fullFlow(page, realUrl, /^local:[A-Za-z0-9_-]+$/, "real");
  if (evidenceDir) writeFileSync(`${evidenceDir}/real-job.json`, JSON.stringify({ jobId, uploadId }, null, 2));
});
