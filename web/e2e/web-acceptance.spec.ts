import { spawn, type ChildProcess } from "node:child_process";
import { existsSync, symlinkSync } from "node:fs";
import http from "node:http";
import type { AddressInfo } from "node:net";
import { resolve } from "node:path";
import { expect, test, type Page } from "@playwright/test";

const TENANT_A_KEY = "vs_test_tenant_a_key_0001";
const TENANT_B_KEY = "vs_test_tenant_b_key_0002";

const UPLOAD_ID = "11111111-1111-4111-8111-111111111111";
const JOB_PASS_ID = "22222222-2222-4222-8222-222222222222";
const JOB_REVIEW_ID = "33333333-3333-4333-8333-333333333333";
const JOB_UNSCORED_ID = "44444444-4444-4444-8444-444444444444";
const CLIP_TOP_ID = "55555555-5555-4555-8555-555555555555";
const CLIP_LOW_ID = "66666666-6666-4666-8666-666666666666";
const CUT_CHILD_ID = "77777777-7777-4777-8777-777777777777";
const PUB_YT_ID = "88888888-8888-4888-8888-888888888888";
const PUB_TT_ID = "99999999-9999-4999-8999-999999999999";

interface MockState {
  failClips: boolean;
  failPostAnalytics: boolean;
  cutPayloads: Record<string, unknown>[];
  cutPollCount: number;
  passScorecardVerdict: { verdict: "pending" | "accepted" | "rejected"; note: string; at: string | null };
  unscoredComputed: boolean;
  lastPostAnalyticsDays: string | null;
}

function makeDefaultState(): MockState {
  return {
    failClips: false,
    failPostAnalytics: false,
    cutPayloads: [],
    cutPollCount: 0,
    passScorecardVerdict: { verdict: "pending", note: "", at: null },
    unscoredComputed: false,
    lastPostAnalyticsDays: null,
  };
}

function makePassScorecard(verdict: MockState["passScorecardVerdict"]) {
  const rejected = verdict.verdict === "rejected";
  return {
    schema: 1,
    job_id: JOB_PASS_ID,
    status: "pass",
    output_sha256: "a".repeat(64),
    reference: { profile_id: "bold", width: 1080, height: 1920, fps: 30, duration_s: 32, cuts_per_min: 11.5, median_shot_s: 3.1, wpm: 148, chapter_count: 0 },
    pacing: [
      { name: "pace_median_shot", passed: true, measured: 3.2, band: [2.0, 5.2], reference: 3.1 },
      { name: "cuts_per_min", passed: true, measured: 12.0, band: [7.5, 15.5], reference: 11.5 },
      { name: "wpm", passed: true, measured: 152.0, band: [125.0, 171.0], reference: 148.0 },
      { name: "resolution", passed: true, measured: "1080x1920", band: [0.5625, 0.000926], reference: "1080x1920" },
      { name: "chapters", passed: null, measured: 0, band: null, reference: 0 },
    ],
    rubric: { applicable: true, passed: true, total: 8.8, threshold: 7.5, problems: [] },
    claims: { applicable: true, passed: true, method: "pubmed", rows: 3, changed: 0, problems: [] },
    final_qa: { applicable: true, passed: true, total: 8.4, threshold: 7.5, problems: [] },
    numeric: {
      passed: true,
      checks: [
        { name: "aspect_ratio", passed: true, detail: "1080x1920 vertical" },
        { name: "audio_loudness", passed: true, detail: "-14.2 LUFS" },
      ],
    },
    technical: { passed: true, problems: [] },
    defects: [],
    human_verdict: verdict,
    computed_at: "2026-12-13T18:00:00Z",
    publish_gate: {
      open: !rejected,
      reason: rejected
        ? `a reviewer rejected this video in its scorecard${verdict.note ? `: ${verdict.note}` : ""}`
        : null,
    },
  };
}

function makeNeedsReviewScorecard() {
  return {
    schema: 1,
    job_id: JOB_REVIEW_ID,
    status: "needs_review",
    output_sha256: "b".repeat(64),
    reference: { profile_id: "bold", width: 1080, height: 1920 },
    pacing: [
      { name: "pace_median_shot", passed: true, measured: 3.4, band: [2.0, 5.2], reference: 3.1 },
      { name: "cuts_per_min", passed: false, measured: 2.1, band: [7.5, 15.5], reference: 11.5 },
      { name: "resolution", passed: true, measured: "1080x1920", band: [0.5625, 0.000926], reference: "1080x1920" },
    ],
    rubric: { applicable: true, passed: true, total: 8.2, threshold: 7.5, problems: [] },
    claims: { applicable: true, passed: true, method: "pubmed", rows: 2, changed: 0, problems: [] },
    final_qa: { applicable: true, passed: false, total: 6.1, threshold: 7.5, problems: ["Caption contrast too low on frame 4"] },
    numeric: {
      passed: true,
      checks: [{ name: "aspect_ratio", passed: true, detail: "1080x1920 vertical" }],
    },
    technical: { passed: true, problems: [] },
    defects: [
      "pace cuts_per_min: measured 2.1, band [7.5, 15.5]",
      "final QA failed: Caption contrast too low on frame 4",
    ],
    human_verdict: { verdict: "pending", note: "", at: null },
    computed_at: "2026-12-13T18:05:00Z",
    publish_gate: {
      open: false,
      reason: "needs_review: this video is below the quality bar (pace cuts_per_min: measured 2.1, band [7.5, 15.5])",
    },
  };
}

function tenantForAuth(authHeader: string | undefined): "A" | "B" | null {
  if (authHeader === `Bearer ${TENANT_A_KEY}`) return "A";
  if (authHeader === `Bearer ${TENANT_B_KEY}`) return "B";
  return null;
}

async function readJsonBody(req: http.IncomingMessage): Promise<Record<string, unknown>> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  const raw = Buffer.concat(chunks).toString("utf8").trim();
  return raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
}

async function startMockApi(state: MockState): Promise<{ server: http.Server; url: string }> {
  const server = http.createServer(async (req, res) => {
    const parsed = new URL(req.url ?? "/", "http://127.0.0.1");
    const pathname = parsed.pathname;
    const tenant = tenantForAuth(req.headers.authorization);

    const send = (status: number, body: unknown) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(body));
    };

    if (pathname === "/healthz") return send(200, { ok: true });
    if (!tenant) return send(401, { detail: "invalid api key" });

    if (pathname === "/v1/billing/status") return send(200, { active: true, plan: "pro" });
    if (pathname === "/v1/templates") {
      return send(200, [{ id: "bold", name: "Bold", caption_style: "bold" }]);
    }
    if (pathname === "/v1/recommendations") {
      return send(200, { template: "bold", confidence: "low", reason: "Winner in A/B test #1", scores: {} });
    }

    // Tenant A jobs catalog
    const jobsA: Record<string, Record<string, unknown>> = {
      [JOB_PASS_ID]: {
        id: JOB_PASS_ID,
        topic: "How ocean tides work (uploaded interview)",
        template: "bold",
        kind: "upload",
        source_upload_id: UPLOAD_ID,
        source_job_id: null,
        status: "succeeded",
        stage: "render",
        progress: 1,
        detail: "done",
        attempts: 1,
        error: null,
        result: { width: 1080, height: 1920, duration_ms: 32000, size_bytes: 4_200_000, scenes: 6 },
        created_at: "2026-12-13T17:00:00Z",
        started_at: "2026-12-13T17:00:05Z",
        finished_at: "2026-12-13T17:01:00Z",
        purged_at: null,
      },
      [JOB_REVIEW_ID]: {
        id: JOB_REVIEW_ID,
        topic: "Slow-paced rough draft video",
        template: "bold",
        kind: "video",
        source_upload_id: null,
        source_job_id: null,
        status: "succeeded",
        stage: "render",
        progress: 1,
        detail: "done",
        attempts: 1,
        error: null,
        result: { width: 1080, height: 1920, duration_ms: 48000, size_bytes: 5_100_000, scenes: 3 },
        created_at: "2026-12-13T17:10:00Z",
        started_at: "2026-12-13T17:10:05Z",
        finished_at: "2026-12-13T17:11:00Z",
        purged_at: null,
      },
      [JOB_UNSCORED_ID]: {
        id: JOB_UNSCORED_ID,
        topic: "Freshly rendered unscored video",
        template: "bold",
        kind: "video",
        source_upload_id: null,
        source_job_id: null,
        status: "succeeded",
        stage: "render",
        progress: 1,
        detail: "done",
        attempts: 1,
        error: null,
        result: { width: 1080, height: 1920, duration_ms: 28000, size_bytes: 3_100_000, scenes: 4 },
        created_at: "2026-12-13T17:20:00Z",
        started_at: "2026-12-13T17:20:05Z",
        finished_at: "2026-12-13T17:21:00Z",
        purged_at: null,
      },
      [CLIP_TOP_ID]: {
        id: CLIP_TOP_ID,
        topic: "Never make this tide mistake",
        template: "magic_clips",
        kind: "magic_clip",
        source_upload_id: UPLOAD_ID,
        status: "succeeded",
        stage: "render",
        progress: 1,
        detail: "done",
        attempts: 1,
        error: null,
        result: { width: 1080, height: 1920, duration_ms: 28000, size_bytes: 3_500_000 },
        created_at: "2026-12-13T17:05:00Z",
        started_at: "2026-12-13T17:05:05Z",
        finished_at: "2026-12-13T17:05:40Z",
        purged_at: null,
      },
    };

    if (pathname === `/v1/jobs/${CUT_CHILD_ID}` && req.method === "GET") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      state.cutPollCount += 1;
      const done = state.cutPollCount >= 1;
      return send(200, {
        id: CUT_CHILD_ID,
        topic: "How ocean tides work (uploaded interview)",
        template: "bold",
        kind: "transcript_cut",
        source_job_id: JOB_PASS_ID,
        source_upload_id: UPLOAD_ID,
        status: done ? "succeeded" : "running",
        stage: done ? "render" : "cut",
        progress: done ? 1 : 0.65,
        detail: done ? "done" : "cutting spans",
        attempts: 1,
        error: null,
        result: done ? { width: 1080, height: 1920, duration_ms: 29500, size_bytes: 3_900_000 } : null,
        created_at: "2026-12-13T18:10:00Z",
        started_at: "2026-12-13T18:10:01Z",
        finished_at: done ? "2026-12-13T18:10:05Z" : null,
        purged_at: null,
      });
    }

    const jobMatch = /^\/v1\/jobs\/([^/]+)$/.exec(pathname);
    if (jobMatch && req.method === "GET") {
      if (tenant !== "A" || !jobsA[jobMatch[1]]) return send(404, { detail: "job not found" });
      return send(200, jobsA[jobMatch[1]]);
    }

    const filesMatch = /^\/v1\/jobs\/([^/]+)\/files$/.exec(pathname);
    if (filesMatch && req.method === "GET") {
      const id = filesMatch[1];
      if (tenant !== "A") return send(404, { detail: "job not found" });
      return send(200, {
        expires_in: 900,
        files: {
          "output.mp4": `http://127.0.0.1:${(server.address() as AddressInfo).port}/media/${id}/output.mp4`,
          "captions.srt": `http://127.0.0.1:${(server.address() as AddressInfo).port}/media/${id}/captions.srt`,
        },
      });
    }

    // VS-07-003: GET /v1/clips
    if (pathname === "/v1/clips" && req.method === "GET") {
      if (state.failClips) return send(500, { detail: "clips backend unavailable" });
      if (tenant !== "A") {
        if (parsed.searchParams.get("upload_id") === UPLOAD_ID) return send(404, { detail: "upload not found" });
        return send(200, { clips: [], total: 0 });
      }
      return send(200, {
        total: 2,
        // Intentionally returned unsorted so client/server parser sorting by score descending is also verified.
        clips: [
          {
            job_id: CLIP_LOW_ID,
            batch_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            upload_id: UPLOAD_ID,
            clip_index: 2,
            status: "succeeded",
            progress: 1,
            stage: "render",
            error: null,
            start_ms: 42000,
            end_ms: 68000,
            duration_ms: 26000,
            render_seconds: 26,
            score: 0.71,
            reasons: ["clean takeaway", "steady pacing"],
            title: "Why spring tides peak twice monthly",
            virality: { total: 68, shareability: 66, hook_strength: 70, story_quality: 69, emotional_impact: 64 },
            hook_preview: "Twice every month the sun and moon align to amplify the bulge.",
            transcript_text: "Twice every month...",
            caption_style: "bold",
            created_at: "2026-12-13T17:05:00Z",
            finished_at: "2026-12-13T17:05:35Z",
            result: null,
          },
          {
            job_id: CLIP_TOP_ID,
            batch_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            upload_id: UPLOAD_ID,
            clip_index: 1,
            status: "succeeded",
            progress: 1,
            stage: "render",
            error: null,
            start_ms: 5000,
            end_ms: 33000,
            duration_ms: 28000,
            render_seconds: 28,
            score: 0.94,
            reasons: ["strong opening hook", "direct viewer address"],
            title: "Never make this tide mistake",
            virality: { total: 89, shareability: 91, hook_strength: 94, story_quality: 85, emotional_impact: 84 },
            hook_preview: "Never assume low tide means the water stays out for hours.",
            transcript_text: "Never assume low tide...",
            caption_style: "bold",
            created_at: "2026-12-13T17:05:00Z",
            finished_at: "2026-12-13T17:05:40Z",
            result: null,
          },
        ],
      });
    }

    // VS-08-002: GET /v1/jobs/{id}/transcript & POST /v1/jobs/{id}/transcript/cuts
    if (pathname === `/v1/jobs/${JOB_PASS_ID}/transcript` && req.method === "GET") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      return send(200, {
        job_id: JOB_PASS_ID,
        source_job_id: null,
        source_upload_id: UPLOAD_ID,
        language: "en",
        before_duration_ms: 6000,
        after_duration_ms: 5400,
        removed_duration_ms: 600,
        fps: 30,
        speakers: 1,
        words: [
          { index: 0, text: "The", start_ms: 0, end_ms: 300, kept: true, removed_reason: null, speaker: 0 },
          { index: 1, text: "um", start_ms: 300, end_ms: 600, kept: false, removed_reason: "filler", speaker: 0 },
          { index: 2, text: "moon", start_ms: 600, end_ms: 1100, kept: true, removed_reason: null, speaker: 0 },
          { index: 3, text: "actually", start_ms: 1100, end_ms: 1600, kept: true, removed_reason: null, speaker: 0 },
          { index: 4, text: "pulls", start_ms: 1600, end_ms: 2100, kept: true, removed_reason: null, speaker: 0 },
          { index: 5, text: "oceans.", start_ms: 2100, end_ms: 2800, kept: true, removed_reason: null, speaker: 0 },
        ],
        output_words: [],
        turns: [],
        cut_list: null,
        captions: [],
      });
    }

    if (pathname === `/v1/jobs/${JOB_PASS_ID}/transcript/cuts` && req.method === "POST") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      const body = await readJsonBody(req);
      state.cutPayloads.push(body);
      state.cutPollCount = 0;
      return send(202, {
        id: CUT_CHILD_ID,
        topic: "How ocean tides work (uploaded interview)",
        template: "bold",
        kind: "transcript_cut",
        source_job_id: JOB_PASS_ID,
        source_upload_id: UPLOAD_ID,
        status: "running",
        stage: "cut",
        progress: 0.35,
        detail: "cutting deleted words",
        attempts: 1,
        error: null,
        result: null,
        created_at: "2026-12-13T18:10:00Z",
        started_at: "2026-12-13T18:10:01Z",
        finished_at: null,
        purged_at: null,
      });
    }

    // VS-15-007: GET/POST /v1/jobs/{id}/scorecard & POST .../verdict
    if (pathname === `/v1/jobs/${JOB_PASS_ID}/scorecard` && req.method === "GET") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      return send(200, makePassScorecard(state.passScorecardVerdict));
    }
    if (pathname === `/v1/jobs/${JOB_PASS_ID}/scorecard/verdict` && req.method === "POST") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      const body = await readJsonBody(req);
      const verdict = body.verdict as "pending" | "accepted" | "rejected";
      state.passScorecardVerdict = {
        verdict,
        note: typeof body.note === "string" ? body.note : "",
        at: verdict === "pending" ? null : "2026-12-13T18:20:00Z",
      };
      return send(200, makePassScorecard(state.passScorecardVerdict));
    }
    if (pathname === `/v1/jobs/${JOB_REVIEW_ID}/scorecard` && req.method === "GET") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      return send(200, makeNeedsReviewScorecard());
    }
    if (pathname === `/v1/jobs/${JOB_UNSCORED_ID}/scorecard` && req.method === "GET") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      if (!state.unscoredComputed) return send(404, { detail: "no scorecard for this job yet" });
      return send(200, { ...makePassScorecard({ verdict: "pending", note: "", at: null }), job_id: JOB_UNSCORED_ID });
    }
    if (pathname === `/v1/jobs/${JOB_UNSCORED_ID}/scorecard` && req.method === "POST") {
      if (tenant !== "A") return send(404, { detail: "job not found" });
      state.unscoredComputed = true;
      return send(200, { ...makePassScorecard({ verdict: "pending", note: "", at: null }), job_id: JOB_UNSCORED_ID });
    }

    // VS-09-002: GET /v1/analytics & GET /v1/analytics/posts
    if (pathname === "/v1/analytics" && req.method === "GET") {
      if (tenant !== "A") {
        return send(200, {
          jobs_total: 0,
          by_status: {},
          success_rate: null,
          rendered_seconds: 0,
          median_turnaround_s: null,
          p95_turnaround_s: null,
          daily: [],
          by_template: {},
        });
      }
      return send(200, {
        jobs_total: 4,
        by_status: { succeeded: 4, failed: 0 },
        success_rate: 1.0,
        rendered_seconds: 180,
        median_turnaround_s: 42,
        p95_turnaround_s: 65,
        daily: [{ date: "2026-12-13", created: 4, succeeded: 4, failed: 0 }],
        by_template: { bold: { jobs: 4, succeeded: 4, rendered_seconds: 180 } },
      });
    }

    if (pathname === "/v1/analytics/posts" && req.method === "GET") {
      state.lastPostAnalyticsDays = parsed.searchParams.get("days");
      if (state.failPostAnalytics) return send(500, { detail: "post analytics error" });
      if (tenant !== "A") {
        return send(200, {
          window_days: Number(parsed.searchParams.get("days") ?? 30),
          platform: null,
          posts: [],
          totals: { views: 0, watch_seconds: 0, avg_watch_s: null, likes: 0, comments: 0, shares: 0, impressions: null, ctr: null, engagement_rate: null },
          by_platform: {},
          daily: [],
        });
      }
      return send(200, {
        window_days: Number(parsed.searchParams.get("days") ?? 30),
        platform: null,
        totals: {
          views: 12450,
          watch_seconds: 78600,
          avg_watch_s: 6.31,
          likes: 940,
          comments: 112,
          shares: 193,
          impressions: 62000,
          ctr: 0.2008,
          engagement_rate: 0.1,
        },
        by_platform: {
          youtube: { views: 8450, watch_seconds: 54000, avg_watch_s: 6.39, likes: 620, comments: 80, shares: 110, impressions: 42000, ctr: 0.201, engagement_rate: 0.0958 },
          tiktok: { views: 4000, watch_seconds: 24600, avg_watch_s: 6.15, likes: 320, comments: 32, shares: 83, impressions: 20000, ctr: 0.2, engagement_rate: 0.1088 },
        },
        posts: [
          {
            publication_id: PUB_YT_ID,
            platform: "youtube",
            external_post_id: "yt_tide_01",
            post_url: "https://youtube.com/shorts/yt_tide_01",
            job_id: JOB_PASS_ID,
            experiment_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            variant_key: "A",
            title: "How ocean tides work",
            state: "published",
            last_synced_at: "2026-12-13T18:00:00Z",
            last_sync_error: null,
            views: 8450,
            watch_seconds: 54000,
            avg_watch_s: 6.39,
            likes: 620,
            comments: 80,
            shares: 110,
            impressions: 42000,
            ctr: 0.201,
            engagement_rate: 0.0958,
          },
          {
            publication_id: PUB_TT_ID,
            platform: "tiktok",
            external_post_id: "tt_clip_01",
            post_url: "https://www.tiktok.com/@demo/video/12345",
            job_id: CLIP_TOP_ID,
            experiment_id: null,
            variant_key: null,
            title: "Never make this tide mistake",
            state: "published",
            last_synced_at: "2026-12-13T18:00:00Z",
            last_sync_error: null,
            views: 4000,
            watch_seconds: 24600,
            avg_watch_s: 6.15,
            likes: 320,
            comments: 32,
            shares: 83,
            impressions: 20000,
            ctr: 0.2,
            engagement_rate: 0.1088,
          },
        ],
        daily: [],
      });
    }

    return send(404, { detail: `unhandled route ${pathname}` });
  });

  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const port = (server.address() as AddressInfo).port;
  return { server, url: `http://127.0.0.1:${port}` };
}

async function getFreePort(): Promise<number> {
  const probe = http.createServer();
  await new Promise<void>((resolve) => probe.listen(0, "127.0.0.1", () => resolve()));
  const port = (probe.address() as AddressInfo).port;
  await new Promise<void>((resolve) => probe.close(() => resolve()));
  return port;
}

async function waitForServer(url: string, timeoutMs = 30_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.status < 500) return;
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

const mockState = makeDefaultState();
let mockApi: { server: http.Server; url: string };
let nextProc: ChildProcess;
let webBaseUrl = "";

test.describe.serial("web acceptance views (VS-07-003, VS-08-002, VS-09-002, VS-15-007)", () => {
  test.beforeAll(async () => {
    test.setTimeout(180_000);
    mockApi = await startMockApi(mockState);
    const webPort = await getFreePort();
    webBaseUrl = `http://localhost:${webPort}`;
    const standaloneDir = resolve(process.cwd(), ".next/standalone");
    const standaloneServer = resolve(standaloneDir, "server.js");
    const env = {
      ...process.env,
      PORT: String(webPort),
      VS_API_URL: mockApi.url,
      VS_STUDIO_WEB_ORIGIN: webBaseUrl,
      VS_PUBLIC_BASE_URL: webBaseUrl,
    };

    let stderrBuf = "";
    if (existsSync(standaloneServer)) {
      const staticLink = resolve(standaloneDir, ".next/static");
      if (!existsSync(staticLink)) symlinkSync(resolve(process.cwd(), ".next/static"), staticLink, "dir");
      const publicLink = resolve(standaloneDir, "public");
      if (!existsSync(publicLink) && existsSync(resolve(process.cwd(), "public"))) {
        symlinkSync(resolve(process.cwd(), "public"), publicLink, "dir");
      }
      nextProc = spawn(process.execPath, [standaloneServer], { cwd: standaloneDir, env, stdio: "pipe" });
    } else {
      nextProc = spawn("pnpm", ["exec", "next", "start", "-H", "127.0.0.1", "-p", String(webPort)], {
        cwd: process.cwd(),
        env,
        stdio: "pipe",
      });
    }
    nextProc.stderr?.on("data", (chunk) => {
      const s = String(chunk);
      stderrBuf += s;
      if (process.env.DEBUG_NEXT_STDERR) process.stderr.write(s);
    });
    try {
      await waitForServer(`${webBaseUrl}/login`, 120_000);
    } catch (err) {
      throw new Error(`${String(err)}\nNext.js stderr:\n${stderrBuf}`);
    }
  });

  test.beforeEach(() => {
    Object.assign(mockState, makeDefaultState());
  });

  test.afterAll(async () => {
    nextProc?.kill("SIGTERM");
    await new Promise<void>((resolve) => mockApi?.server.close(() => resolve()));
  });

  async function setTenantKey(page: Page, key: string) {
    await page.context().clearCookies();
    await page.context().addCookies([{ name: "vs_key", value: key, url: webBaseUrl }]);
  }

  test("VS-07-003: /clips lists clips sorted by score with reasons and download links + tenant isolation & error states", async ({
    page,
  }) => {
    await setTenantKey(page, TENANT_A_KEY);
    await page.goto(`${webBaseUrl}/clips`);

    await expect(page.getByRole("heading", { name: "Clips" })).toBeVisible();
    const rows = page.getByTestId("clip-row");
    await expect(rows).toHaveCount(2);

    // Highest score (0.94) must come first even though mock API returned 0.71 before 0.94.
    const scores = await rows.evaluateAll((els) => els.map((e) => Number(e.getAttribute("data-clip-score"))));
    expect(scores).toEqual([0.94, 0.71]);
    await expect(rows.nth(0)).toContainText("Never make this tide mistake");
    await expect(rows.nth(0)).toContainText("Score 0.94");
    await expect(rows.nth(0)).toContainText("strong opening hook");
    await expect(rows.nth(0).getByRole("link", { name: "Download MP4" })).toHaveAttribute("href", /output\.mp4/);

    if (process.env.SAVE_ACCEPTANCE_SCREENSHOTS) {
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.screenshot({ path: `${process.env.SAVE_ACCEPTANCE_SCREENSHOTS}/vs-07-003-clips.png`, fullPage: true });
    }

    // Tenant isolation: tenant B never sees tenant A's clips.
    await setTenantKey(page, TENANT_B_KEY);
    await page.goto(`${webBaseUrl}/clips`);
    await expect(page.getByText("No clips yet")).toBeVisible();
    await expect(page.getByText("Never make this tide mistake")).toHaveCount(0);

    // Error state: API 500 shows a clear notice.
    await setTenantKey(page, TENANT_A_KEY);
    mockState.failClips = true;
    await page.goto(`${webBaseUrl}/clips`);
    await expect(page.getByRole("alert").filter({ hasText: "Clips are unavailable right now" })).toBeVisible();
  });

  test("VS-08-002 + VS-15-007: JobDetail shows quality scorecard, publish gate, transcript word deletion, and job clips", async ({
    page,
  }) => {
    await setTenantKey(page, TENANT_A_KEY);
    await page.goto(`${webBaseUrl}/jobs/${JOB_PASS_ID}`);

    // VS-15-007: Passing scorecard + Open publish gate + per-check Pass badges.
    const scorecard = page.getByTestId("quality-scorecard");
    await expect(scorecard).toBeVisible();
    await expect(scorecard.getByTestId("scorecard-overall")).toHaveText("Pass");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("Publish gate: Open");
    await expect(scorecard.getByTestId("scorecard-checks")).toContainText("Median shot length");
    await expect(scorecard.getByTestId("scorecard-checks")).toContainText("Script rubric");
    await expect(scorecard.getByTestId("scorecard-checks")).toContainText("Claim verification");
    await expect(scorecard.getByTestId("scorecard-checks")).toContainText("Final QA");

    // VS-07-003 embedded clips section on the job page.
    await expect(page.getByTestId("job-clips-section")).toContainText("Never make this tide mistake");

    // VS-08-002: Select words and POST to /v1/jobs/{id}/transcript/cuts, then observe re-render status.
    const transcriptSection = page.getByTestId("transcript-cuts-section");
    await expect(transcriptSection).toBeVisible();
    const actuallyBtn = transcriptSection.getByRole("button", { name: "actually", exact: true });
    await actuallyBtn.click();
    await expect(actuallyBtn).toHaveAttribute("aria-pressed", "true");
    await expect(transcriptSection).toContainText("1 word marked for deletion");

    await transcriptSection.getByRole("button", { name: "Delete words & re-render" }).click();
    const statusBox = transcriptSection.getByTestId("transcript-cut-status");
    await expect(statusBox).toBeVisible();
    await expect(statusBox).toContainText("Re-render status");
    await expect(statusBox.getByRole("link", { name: "Open re-rendered video" })).toHaveAttribute(
      "href",
      `/jobs/${CUT_CHILD_ID}`,
    );

    // Wait for poll to transition child job from running -> succeeded ("Ready").
    await expect(statusBox).toContainText("Ready", { timeout: 10_000 });
    expect(mockState.cutPayloads).toHaveLength(1);
    expect(mockState.cutPayloads[0]).toMatchObject({ deleted_word_indices: [3] });

    if (process.env.SAVE_ACCEPTANCE_SCREENSHOTS) {
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.screenshot({
        path: `${process.env.SAVE_ACCEPTANCE_SCREENSHOTS}/vs-08-002-vs-15-007-job-pass.png`,
        fullPage: true,
      });
    }

    // Rejecting via human verdict closes the publish gate immediately.
    await scorecard.getByLabel("Reviewer note").fill("Audio pop at 0:12");
    await scorecard.getByRole("button", { name: "Reject" }).click();
    await expect(scorecard.getByTestId("scorecard-verdict")).toHaveText("rejected");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("Publish gate: Blocked");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("Audio pop at 0:12");

    // Tenant B cannot view Tenant A's job, transcript, or scorecard.
    await setTenantKey(page, TENANT_B_KEY);
    const foreignRes = await page.goto(`${webBaseUrl}/jobs/${JOB_PASS_ID}`);
    expect(foreignRes?.status()).toBe(404);
    expect((await page.request.get(`${webBaseUrl}/api/jobs/${JOB_PASS_ID}/transcript`)).status()).toBe(404);
    expect((await page.request.get(`${webBaseUrl}/api/jobs/${JOB_PASS_ID}/scorecard`)).status()).toBe(404);
  });

  test("VS-15-007: needs_review and unscored jobs show blocked publish gate and allow running scorecard", async ({
    page,
  }) => {
    await setTenantKey(page, TENANT_A_KEY);
    await page.goto(`${webBaseUrl}/jobs/${JOB_REVIEW_ID}`);

    const scorecard = page.getByTestId("quality-scorecard");
    await expect(scorecard.getByTestId("scorecard-overall")).toHaveText("Needs review");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("Publish gate: Blocked");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("below the quality bar");
    await expect(scorecard.locator('[data-testid="scorecard-check-row"][data-outcome="fail"]')).toHaveCount(2);

    if (process.env.SAVE_ACCEPTANCE_SCREENSHOTS) {
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.screenshot({
        path: `${process.env.SAVE_ACCEPTANCE_SCREENSHOTS}/vs-15-007-job-needs-review.png`,
        fullPage: true,
      });
    }

    // Unscored job starts as Not scored + Blocked, then Run scorecard computes it.
    await page.goto(`${webBaseUrl}/jobs/${JOB_UNSCORED_ID}`);
    await expect(scorecard.getByTestId("scorecard-overall")).toHaveText("Not scored");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("Publish gate: Blocked");
    await scorecard.getByRole("button", { name: "Run scorecard" }).click();
    await expect(scorecard.getByTestId("scorecard-overall")).toHaveText("Pass");
    await expect(scorecard.getByTestId("publish-gate")).toContainText("Publish gate: Open");
  });

  test("VS-09-002: /stats renders per-post views and engagement with tenant isolation, empty, and error states", async ({
    page,
  }) => {
    await setTenantKey(page, TENANT_A_KEY);
    await page.goto(`${webBaseUrl}/stats`);

    const section = page.getByTestId("post-analytics-section");
    await expect(section).toBeVisible();
    await expect(section).toContainText("12,450");
    await expect(section).toContainText("10.0%");

    const rows = section.getByTestId("post-analytics-row");
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0)).toContainText("How ocean tides work");
    await expect(rows.nth(0)).toContainText("YouTube");
    await expect(rows.nth(0)).toContainText("8,450");
    await expect(rows.nth(0)).toContainText("9.6%");
    await expect(rows.nth(1)).toContainText("Never make this tide mistake");
    await expect(rows.nth(1)).toContainText("TikTok");
    await expect(rows.nth(1)).toContainText("4,000");

    if (process.env.SAVE_ACCEPTANCE_SCREENSHOTS) {
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.screenshot({ path: `${process.env.SAVE_ACCEPTANCE_SCREENSHOTS}/vs-09-002-stats.png`, fullPage: true });
    }

    // Switching time window passes ?days=7 to /v1/analytics/posts.
    await page.getByRole("link", { name: "7 days" }).click();
    await expect(page).toHaveURL(/days=7/);
    expect(mockState.lastPostAnalyticsDays).toBe("7");

    // Tenant isolation + empty state: tenant B sees empty post analytics, never tenant A's posts.
    await setTenantKey(page, TENANT_B_KEY);
    await page.goto(`${webBaseUrl}/stats`);
    await expect(page.getByTestId("post-analytics-empty")).toBeVisible();
    await expect(page.getByText("How ocean tides work")).toHaveCount(0);

    // Error state: API 500 shows inline warning without crashing the stats page.
    await setTenantKey(page, TENANT_A_KEY);
    mockState.failPostAnalytics = true;
    await page.goto(`${webBaseUrl}/stats`);
    await expect(page.getByRole("heading", { name: "Stats" })).toBeVisible();
    await expect(page.getByText("Post analytics are unavailable right now")).toBeVisible();
  });
});
