import { expect, test } from "@playwright/test";
import {
  buildTranscriptCutPayload,
  flattenScorecardChecks,
  formatPercent,
  parseJobTranscript,
  parseMagicClipsList,
  parsePostAnalytics,
  parseQualityScorecard,
  safeExternalHttpUrl,
  sortClipsByScore,
} from "../lib/acceptance";

test("parseMagicClipsList sorts clips strictly by score descending then start_ms", () => {
  const parsed = parseMagicClipsList({
    total: 3,
    clips: [
      {
        job_id: "00000000-0000-4000-8000-000000000001",
        clip_index: 1,
        status: "succeeded",
        start_ms: 10000,
        end_ms: 35000,
        duration_ms: 25000,
        render_seconds: 25,
        score: 0.72,
        reasons: ["clear payoff"],
        title: "Middle clip",
        virality: { total: 65, shareability: 60, hook_strength: 70, story_quality: 65, emotional_impact: 60 },
        hook_preview: "Here is what happened next",
      },
      {
        job_id: "00000000-0000-4000-8000-000000000002",
        clip_index: 2,
        status: "succeeded",
        start_ms: 40000,
        end_ms: 70000,
        duration_ms: 30000,
        render_seconds: 30,
        score: 0.94,
        reasons: ["strong opening hook", "emotional spike"],
        title: "Top clip",
        virality: { total: 88, shareability: 90, hook_strength: 92, story_quality: 84, emotional_impact: 85 },
        hook_preview: "Never make this mistake",
      },
      {
        job_id: "00000000-0000-4000-8000-000000000003",
        clip_index: 3,
        status: "running",
        progress: 0.5,
        start_ms: 5000,
        end_ms: 25000,
        duration_ms: 20000,
        render_seconds: 20,
        score: 0.94,
        reasons: ["tie score earlier start"],
        title: "Earlier tie clip",
      },
    ],
  });

  expect(parsed).not.toBeNull();
  expect(parsed!.total).toBe(3);
  expect(parsed!.clips.map((c) => c.title)).toEqual(["Earlier tie clip", "Top clip", "Middle clip"]);
  expect(parsed!.clips[1].reasons).toEqual(["strong opening hook", "emotional spike"]);
  expect(sortClipsByScore(parsed!.clips).map((c) => c.score)).toEqual([0.94, 0.94, 0.72]);
  expect(parseMagicClipsList(null)).toBeNull();
  expect(parseMagicClipsList({ clips: "not-an-array" })).toBeNull();
});

test("parseJobTranscript and buildTranscriptCutPayload validate word deletion bounds", () => {
  const tr = parseJobTranscript({
    job_id: "00000000-0000-4000-8000-000000000010",
    language: "en",
    before_duration_ms: 6000,
    after_duration_ms: 5000,
    removed_duration_ms: 1000,
    fps: 30,
    speakers: 1,
    words: [
      { index: 0, text: "Hello", start_ms: 0, end_ms: 500, kept: true, removed_reason: null, speaker: 0 },
      { index: 1, text: "um", start_ms: 500, end_ms: 800, kept: false, removed_reason: "filler", speaker: 0 },
      { index: 2, text: "world", start_ms: 800, end_ms: 1400, kept: true, removed_reason: null, speaker: 0 },
    ],
  });
  expect(tr).not.toBeNull();
  expect(tr!.words).toHaveLength(3);

  // Empty selection without flags is rejected.
  expect(buildTranscriptCutPayload(tr!.words, new Set())).toEqual({
    ok: false,
    error: "Select at least one word to delete (or choose a cleanup option).",
  });

  // Deleting every kept word is rejected (index 1 is already cut, so selecting 0 and 2 leaves 0 kept words).
  expect(buildTranscriptCutPayload(tr!.words, new Set([0, 2]))).toEqual({
    ok: false,
    error: "Keep at least one word in the transcript.",
  });

  // Deleting one kept word produces sorted indices and ignores already-removed word indices.
  expect(buildTranscriptCutPayload(tr!.words, new Set([2, 1]))).toEqual({
    ok: true,
    payload: {
      deleted_word_indices: [2],
      remove_fillers: false,
      remove_silences: false,
      burn_captions: true,
    },
  });
});

test("parsePostAnalytics extracts per-post views, watch time, engagement, and safe URLs", () => {
  const parsed = parsePostAnalytics({
    window_days: 30,
    platform: null,
    totals: {
      views: 1500,
      watch_seconds: 9000,
      avg_watch_s: 6,
      likes: 120,
      comments: 15,
      shares: 15,
      impressions: 10000,
      ctr: 0.15,
      engagement_rate: 0.1,
    },
    by_platform: {
      youtube: {
        views: 1500,
        watch_seconds: 9000,
        avg_watch_s: 6,
        likes: 120,
        comments: 15,
        shares: 15,
        impressions: 10000,
        ctr: 0.15,
        engagement_rate: 0.1,
      },
    },
    posts: [
      {
        publication_id: "00000000-0000-4000-8000-000000000099",
        platform: "youtube",
        external_post_id: "yt_abc123",
        post_url: "https://youtube.com/shorts/yt_abc123",
        job_id: "00000000-0000-4000-8000-000000000011",
        experiment_id: null,
        variant_key: "A",
        title: "Why tides move",
        state: "published",
        last_synced_at: "2026-12-13T12:00:00Z",
        last_sync_error: null,
        views: 1500,
        watch_seconds: 9000,
        avg_watch_s: 6,
        likes: 120,
        comments: 15,
        shares: 15,
        impressions: 10000,
        ctr: 0.15,
        engagement_rate: 0.1,
      },
    ],
  });

  expect(parsed).not.toBeNull();
  expect(parsed!.posts).toHaveLength(1);
  expect(parsed!.posts[0].views).toBe(1500);
  expect(formatPercent(parsed!.posts[0].engagement_rate)).toBe("10.0%");
  expect(formatPercent(null)).toBe("—");
  expect(safeExternalHttpUrl("https://youtube.com/shorts/abc")).toBe("https://youtube.com/shorts/abc");
  expect(safeExternalHttpUrl("javascript:alert(1)")).toBeNull();
  expect(parsePostAnalytics({ posts: [] })).toBeNull();
});

test("parseQualityScorecard and flattenScorecardChecks expose per-check outcomes and publish gate", () => {
  const card = parseQualityScorecard({
    schema: 1,
    job_id: "00000000-0000-4000-8000-000000000022",
    status: "needs_review",
    output_sha256: "a".repeat(64),
    reference: { profile_id: "bold", width: 1080, height: 1920 },
    pacing: [
      { name: "pace_median_shot", passed: true, measured: 3.2, band: [2.0, 5.0], reference: 3.5 },
      { name: "cuts_per_min", passed: false, measured: 2.0, band: [8.0, 16.0], reference: 12.0 },
      { name: "chapters", passed: null, measured: 0, band: null, reference: 0 },
    ],
    rubric: { applicable: true, passed: true, total: 8.5, threshold: 7.5 },
    claims: { applicable: true, passed: true, method: "pubmed", rows: 4, changed: 0 },
    final_qa: { applicable: true, passed: false, total: 6.0, threshold: 7.5 },
    numeric: {
      passed: true,
      checks: [{ name: "aspect_ratio", passed: true, detail: "1080x1920 vertical" }],
    },
    technical: { passed: true, problems: [] },
    defects: ["pace cuts_per_min: measured 2.0, band [8.0, 16.0]"],
    human_verdict: { verdict: "pending", note: "", at: null },
    computed_at: "2026-12-13T20:00:00Z",
    publish_gate: { open: false, reason: "needs_review: this video is below the quality bar" },
  });

  expect(card).not.toBeNull();
  expect(card!.status).toBe("needs_review");
  expect(card!.publish_gate.open).toBe(false);

  const rows = flattenScorecardChecks(card!);
  expect(rows.find((r) => r.id === "pace:pace_median_shot")?.outcome).toBe("pass");
  expect(rows.find((r) => r.id === "pace:cuts_per_min")?.outcome).toBe("fail");
  expect(rows.find((r) => r.id === "pace:chapters")?.outcome).toBe("na");
  expect(rows.find((r) => r.id === "director:rubric")?.outcome).toBe("pass");
  expect(rows.find((r) => r.id === "director:final_qa")?.outcome).toBe("fail");
  expect(rows.find((r) => r.id === "numeric:aspect_ratio")?.outcome).toBe("pass");
  expect(rows.find((r) => r.id === "technical:media")?.outcome).toBe("pass");
});
