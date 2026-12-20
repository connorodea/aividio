import type { JobStatus } from "./types";

/* ---------- VS-07-003: Magic Clips (GET /v1/clips) ---------- */

export interface ClipVirality {
  total: number;
  shareability: number;
  hook_strength: number;
  story_quality: number;
  emotional_impact: number;
}

export interface MagicClipJob {
  job_id: string;
  batch_id: string | null;
  upload_id: string | null;
  clip_index: number;
  status: JobStatus;
  progress: number;
  stage: string | null;
  error: string | null;
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  render_seconds: number;
  score: number;
  reasons: string[];
  title: string;
  virality: ClipVirality;
  hook_preview: string;
  transcript_text: string;
  caption_style: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface MagicClipsList {
  clips: MagicClipJob[];
  total: number;
}

const VALID_JOB_STATUSES = new Set<JobStatus>(["queued", "running", "succeeded", "failed", "cancelled"]);

function asNumber(v: unknown, fallback = 0): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback;
}

function asNullableNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function asString(v: unknown, fallback = ""): string {
  return typeof v === "string" ? v : fallback;
}

function asNullableString(v: unknown): string | null {
  return typeof v === "string" ? v : null;
}

function asStringArray(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
}

/** Sort clips strictly by score descending, then start_ms ascending, then job_id (matches clips_api._sort_clip_jobs). */
export function sortClipsByScore(clips: MagicClipJob[]): MagicClipJob[] {
  return [...clips].sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    if (a.start_ms !== b.start_ms) return a.start_ms - b.start_ms;
    return a.job_id.localeCompare(b.job_id);
  });
}

export function parseMagicClipsList(raw: unknown): MagicClipsList | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (!Array.isArray(obj.clips)) return null;
  const clips: MagicClipJob[] = [];
  for (const item of obj.clips) {
    if (!item || typeof item !== "object") continue;
    const c = item as Record<string, unknown>;
    if (typeof c.job_id !== "string") continue;
    const rawStatus = asString(c.status, "queued") as JobStatus;
    const status: JobStatus = VALID_JOB_STATUSES.has(rawStatus) ? rawStatus : "queued";
    const vir = (c.virality && typeof c.virality === "object" ? c.virality : {}) as Record<string, unknown>;
    clips.push({
      job_id: c.job_id,
      batch_id: asNullableString(c.batch_id),
      upload_id: asNullableString(c.upload_id),
      clip_index: asNumber(c.clip_index, 1),
      status,
      progress: asNumber(c.progress, 0),
      stage: asNullableString(c.stage),
      error: asNullableString(c.error),
      start_ms: asNumber(c.start_ms, 0),
      end_ms: asNumber(c.end_ms, 0),
      duration_ms: asNumber(c.duration_ms, 0),
      render_seconds: asNumber(c.render_seconds, 0),
      score: asNumber(c.score, 0),
      reasons: asStringArray(c.reasons),
      title: asString(c.title, `Clip ${asNumber(c.clip_index, 1)}`),
      virality: {
        total: asNumber(vir.total, 0),
        shareability: asNumber(vir.shareability, 0),
        hook_strength: asNumber(vir.hook_strength, 0),
        story_quality: asNumber(vir.story_quality, 0),
        emotional_impact: asNumber(vir.emotional_impact, 0),
      },
      hook_preview: asString(c.hook_preview),
      transcript_text: asString(c.transcript_text),
      caption_style: asNullableString(c.caption_style),
      created_at: asString(c.created_at),
      finished_at: asNullableString(c.finished_at),
    });
  }
  const sorted = sortClipsByScore(clips);
  const total = typeof obj.total === "number" && Number.isFinite(obj.total) ? obj.total : sorted.length;
  return { clips: sorted, total };
}

/* ---------- VS-08-002: Transcript word deletion (GET /v1/jobs/{id}/transcript) ---------- */

export interface TranscriptWord {
  index: number;
  text: string;
  start_ms: number;
  end_ms: number;
  kept: boolean;
  removed_reason: string | null;
  speaker: number;
}

export interface JobTranscript {
  job_id: string;
  language: string;
  before_duration_ms: number;
  after_duration_ms: number;
  removed_duration_ms: number;
  fps: number;
  speakers: number;
  words: TranscriptWord[];
}

export function parseJobTranscript(raw: unknown): JobTranscript | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (typeof obj.job_id !== "string" || !Array.isArray(obj.words)) return null;
  const words: TranscriptWord[] = [];
  for (const item of obj.words) {
    if (!item || typeof item !== "object") continue;
    const w = item as Record<string, unknown>;
    if (typeof w.index !== "number" || typeof w.text !== "string") continue;
    words.push({
      index: w.index,
      text: w.text,
      start_ms: asNumber(w.start_ms, 0),
      end_ms: asNumber(w.end_ms, 0),
      kept: w.kept !== false,
      removed_reason: asNullableString(w.removed_reason),
      speaker: asNumber(w.speaker, 0),
    });
  }
  return {
    job_id: obj.job_id,
    language: asString(obj.language, "en"),
    before_duration_ms: asNumber(obj.before_duration_ms, 0),
    after_duration_ms: asNumber(obj.after_duration_ms, 0),
    removed_duration_ms: asNumber(obj.removed_duration_ms, 0),
    fps: asNumber(obj.fps, 30),
    speakers: asNumber(obj.speakers, words.length > 0 ? 1 : 0),
    words,
  };
}

/** Build a validated POST /v1/jobs/{id}/transcript/cuts payload, or return an error message. */
export function buildTranscriptCutPayload(
  words: TranscriptWord[],
  selectedIndices: ReadonlySet<number>,
  opts: { removeFillers?: boolean; removeSilences?: boolean; burnCaptions?: boolean } = {},
): { ok: true; payload: Record<string, unknown> } | { ok: false; error: string } {
  const keptWords = words.filter((w) => w.kept);
  const keptIndexSet = new Set(keptWords.map((w) => w.index));
  const deleted = [...selectedIndices].filter((idx) => keptIndexSet.has(idx)).sort((a, b) => a - b);
  const removeFillers = Boolean(opts.removeFillers);
  const removeSilences = Boolean(opts.removeSilences);

  if (deleted.length === 0 && !removeFillers && !removeSilences) {
    return { ok: false, error: "Select at least one word to delete (or choose a cleanup option)." };
  }
  if (keptWords.length > 0 && deleted.length >= keptWords.length) {
    return { ok: false, error: "Keep at least one word in the transcript." };
  }
  return {
    ok: true,
    payload: {
      deleted_word_indices: deleted,
      remove_fillers: removeFillers,
      remove_silences: removeSilences,
      burn_captions: opts.burnCaptions ?? true,
    },
  };
}

/* ---------- VS-09-002: Post analytics (GET /v1/analytics/posts) ---------- */

export interface PostMetricTotals {
  views: number;
  watch_seconds: number;
  avg_watch_s: number | null;
  likes: number;
  comments: number;
  shares: number;
  impressions: number | null;
  ctr: number | null;
  engagement_rate: number | null;
}

export interface PostAnalyticsRow extends PostMetricTotals {
  publication_id: string;
  platform: string;
  external_post_id: string | null;
  post_url: string | null;
  job_id: string | null;
  experiment_id: string | null;
  variant_key: string | null;
  title: string;
  state: string;
  last_synced_at: string | null;
  last_sync_error: string | null;
}

export interface PostAnalyticsSummary {
  window_days: number;
  platform: string | null;
  posts: PostAnalyticsRow[];
  totals: PostMetricTotals;
  by_platform: Record<string, PostMetricTotals>;
}

function parseMetricTotals(raw: unknown): PostMetricTotals {
  const obj = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  return {
    views: asNumber(obj.views, 0),
    watch_seconds: asNumber(obj.watch_seconds, 0),
    avg_watch_s: asNullableNumber(obj.avg_watch_s),
    likes: asNumber(obj.likes, 0),
    comments: asNumber(obj.comments, 0),
    shares: asNumber(obj.shares, 0),
    impressions: asNullableNumber(obj.impressions),
    ctr: asNullableNumber(obj.ctr),
    engagement_rate: asNullableNumber(obj.engagement_rate),
  };
}

export function parsePostAnalytics(raw: unknown): PostAnalyticsSummary | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (!Array.isArray(obj.posts) || typeof obj.totals !== "object" || obj.totals === null) return null;
  const posts: PostAnalyticsRow[] = [];
  for (const item of obj.posts) {
    if (!item || typeof item !== "object") continue;
    const p = item as Record<string, unknown>;
    if (typeof p.publication_id !== "string" || typeof p.platform !== "string") continue;
    posts.push({
      publication_id: p.publication_id,
      platform: p.platform,
      external_post_id: asNullableString(p.external_post_id),
      post_url: asNullableString(p.post_url),
      job_id: asNullableString(p.job_id),
      experiment_id: asNullableString(p.experiment_id),
      variant_key: asNullableString(p.variant_key),
      title: asString(p.title),
      state: asString(p.state),
      last_synced_at: asNullableString(p.last_synced_at),
      last_sync_error: asNullableString(p.last_sync_error),
      ...parseMetricTotals(p),
    });
  }
  const byPlatformRaw =
    obj.by_platform && typeof obj.by_platform === "object" ? (obj.by_platform as Record<string, unknown>) : {};
  const by_platform: Record<string, PostMetricTotals> = {};
  for (const [k, v] of Object.entries(byPlatformRaw)) {
    by_platform[k] = parseMetricTotals(v);
  }
  return {
    window_days: asNumber(obj.window_days, 30),
    platform: asNullableString(obj.platform),
    posts,
    totals: parseMetricTotals(obj.totals),
    by_platform,
  };
}

export function safeExternalHttpUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

export function formatPercent(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)}%`;
}

/* ---------- VS-15-007: Quality scorecard & publish gate (GET /v1/jobs/{id}/scorecard) ---------- */

export interface ScorecardPaceCheck {
  name: string;
  passed: boolean | null;
  measured: number | string | null;
  band: number[] | null;
  reference: number | string | null;
}

export interface ScorecardNumericCheck {
  name: string;
  passed: boolean;
  detail: string;
}

export interface ScorecardGateSection {
  applicable: boolean;
  passed?: boolean;
  total?: number | null;
  threshold?: number | null;
  method?: string | null;
  coverage?: number | null;
  rows?: number;
  changed?: number;
  problems?: string[];
}

export interface QualityScorecardData {
  schema: number;
  job_id: string;
  status: "pass" | "needs_review";
  output_sha256: string;
  reference: { profile_id: string | null; width?: number; height?: number } | null;
  pacing: ScorecardPaceCheck[];
  rubric: ScorecardGateSection;
  claims: ScorecardGateSection;
  final_qa: ScorecardGateSection;
  numeric: { passed: boolean; checks: ScorecardNumericCheck[] };
  technical: { passed: boolean; problems: string[] };
  defects: string[];
  human_verdict: { verdict: "pending" | "accepted" | "rejected"; note: string; at: string | null };
  computed_at: string;
  publish_gate: { open: boolean; reason: string | null };
}

export interface ScorecardCheckRow {
  id: string;
  group: "Pace" | "Director" | "Numeric" | "Technical";
  label: string;
  outcome: "pass" | "fail" | "na";
  detail: string;
}

const PACE_LABELS: Record<string, string> = {
  pace_median_shot: "Median shot length",
  cuts_per_min: "Cuts per minute",
  wpm: "Words per minute",
  resolution: "Resolution & aspect",
  chapters: "Chapters",
};

function parseGateSection(raw: unknown): ScorecardGateSection {
  if (!raw || typeof raw !== "object") return { applicable: false };
  const o = raw as Record<string, unknown>;
  if (o.applicable !== true) return { applicable: false };
  return {
    applicable: true,
    passed: Boolean(o.passed),
    total: asNullableNumber(o.total),
    threshold: asNullableNumber(o.threshold),
    method: asNullableString(o.method),
    coverage: asNullableNumber(o.coverage),
    rows: typeof o.rows === "number" ? o.rows : undefined,
    changed: typeof o.changed === "number" ? o.changed : undefined,
    problems: asStringArray(o.problems),
  };
}

export function parseQualityScorecard(raw: unknown): QualityScorecardData | null {
  if (!raw || typeof raw !== "object") return null;
  const o = raw as Record<string, unknown>;
  if (typeof o.job_id !== "string" || (o.status !== "pass" && o.status !== "needs_review")) return null;
  const pacingRaw = Array.isArray(o.pacing) ? o.pacing : [];
  const pacing: ScorecardPaceCheck[] = pacingRaw
    .filter((x): x is Record<string, unknown> => Boolean(x && typeof x === "object"))
    .map((p) => ({
      name: asString(p.name, "check"),
      passed: typeof p.passed === "boolean" ? p.passed : null,
      measured: typeof p.measured === "number" || typeof p.measured === "string" ? p.measured : null,
      band: Array.isArray(p.band) ? p.band.filter((n): n is number => typeof n === "number") : null,
      reference: typeof p.reference === "number" || typeof p.reference === "string" ? p.reference : null,
    }));

  const numericRaw = (o.numeric && typeof o.numeric === "object" ? o.numeric : {}) as Record<string, unknown>;
  const numericChecks: ScorecardNumericCheck[] = Array.isArray(numericRaw.checks)
    ? numericRaw.checks
        .filter((x): x is Record<string, unknown> => Boolean(x && typeof x === "object"))
        .map((c) => ({
          name: asString(c.name, "check"),
          passed: Boolean(c.passed),
          detail: asString(c.detail),
        }))
    : [];

  const techRaw = (o.technical && typeof o.technical === "object" ? o.technical : {}) as Record<string, unknown>;
  const verdictRaw = (o.human_verdict && typeof o.human_verdict === "object" ? o.human_verdict : {}) as Record<
    string,
    unknown
  >;
  const rawVerdict = asString(verdictRaw.verdict, "pending");
  const verdict =
    rawVerdict === "accepted" || rawVerdict === "rejected" || rawVerdict === "pending" ? rawVerdict : "pending";

  const gateRaw = (o.publish_gate && typeof o.publish_gate === "object" ? o.publish_gate : {}) as Record<
    string,
    unknown
  >;
  const refRaw = o.reference && typeof o.reference === "object" ? (o.reference as Record<string, unknown>) : null;

  return {
    schema: asNumber(o.schema, 1),
    job_id: o.job_id,
    status: o.status,
    output_sha256: asString(o.output_sha256),
    reference: refRaw
      ? {
          profile_id: asNullableString(refRaw.profile_id),
          width: asNullableNumber(refRaw.width) ?? undefined,
          height: asNullableNumber(refRaw.height) ?? undefined,
        }
      : null,
    pacing,
    rubric: parseGateSection(o.rubric),
    claims: parseGateSection(o.claims),
    final_qa: parseGateSection(o.final_qa),
    numeric: { passed: Boolean(numericRaw.passed), checks: numericChecks },
    technical: { passed: Boolean(techRaw.passed), problems: asStringArray(techRaw.problems) },
    defects: asStringArray(o.defects),
    human_verdict: {
      verdict,
      note: asString(verdictRaw.note),
      at: asNullableString(verdictRaw.at),
    },
    computed_at: asString(o.computed_at),
    publish_gate: {
      open: Boolean(gateRaw.open),
      reason: asNullableString(gateRaw.reason),
    },
  };
}

function formatPaceDetail(c: ScorecardPaceCheck): string {
  const measured = c.measured === null ? "—" : String(c.measured);
  if (c.name === "resolution") {
    return c.reference !== null ? `${measured} (ref ${c.reference})` : measured;
  }
  if (c.band && c.band.length === 2) {
    return `${measured} (band ${c.band[0]}–${c.band[1]}${c.reference !== null ? `, ref ${c.reference}` : ""})`;
  }
  if (c.reference !== null) return `${measured} (ref ${c.reference})`;
  return measured;
}

/** Flatten all scorecard checks into a uniform table of Pass / Fail / N/A rows. */
export function flattenScorecardChecks(card: QualityScorecardData): ScorecardCheckRow[] {
  const rows: ScorecardCheckRow[] = [];

  for (const c of card.pacing) {
    rows.push({
      id: `pace:${c.name}`,
      group: "Pace",
      label: PACE_LABELS[c.name] ?? c.name.replaceAll("_", " "),
      outcome: c.passed === null ? "na" : c.passed ? "pass" : "fail",
      detail: formatPaceDetail(c),
    });
  }

  if (card.rubric.applicable) {
    const score =
      card.rubric.total !== null && card.rubric.total !== undefined
        ? `${card.rubric.total.toFixed(1)} / ${card.rubric.threshold?.toFixed(1) ?? "—"}`
        : card.rubric.problems?.[0] ?? "not judged";
    rows.push({
      id: "director:rubric",
      group: "Director",
      label: "Script rubric",
      outcome: card.rubric.passed ? "pass" : "fail",
      detail: score,
    });
  }

  if (card.claims.applicable) {
    const parts: string[] = [];
    if (card.claims.method) parts.push(card.claims.method);
    if (typeof card.claims.rows === "number") parts.push(`${card.claims.rows} checked`);
    if (typeof card.claims.changed === "number" && card.claims.changed > 0) parts.push(`${card.claims.changed} changed`);
    rows.push({
      id: "director:claims",
      group: "Director",
      label: "Claim verification",
      outcome: card.claims.passed ? "pass" : "fail",
      detail: parts.join(" · ") || (card.claims.problems?.[0] ?? "—"),
    });
  }

  if (card.final_qa.applicable) {
    const score =
      card.final_qa.total !== null && card.final_qa.total !== undefined
        ? `${card.final_qa.total.toFixed(1)} / ${card.final_qa.threshold?.toFixed(1) ?? "—"}`
        : card.final_qa.problems?.[0] ?? "not judged";
    rows.push({
      id: "director:final_qa",
      group: "Director",
      label: "Final QA",
      outcome: card.final_qa.passed ? "pass" : "fail",
      detail: score,
    });
  }

  for (const c of card.numeric.checks) {
    rows.push({
      id: `numeric:${c.name}`,
      group: "Numeric",
      label: c.name.replaceAll("_", " "),
      outcome: c.passed ? "pass" : "fail",
      detail: c.detail || (c.passed ? "OK" : "Failed"),
    });
  }

  rows.push({
    id: "technical:media",
    group: "Technical",
    label: "Technical media checks",
    outcome: card.technical.passed ? "pass" : "fail",
    detail: card.technical.passed
      ? "Audio, video & captions verified"
      : card.technical.problems.slice(0, 2).join("; ") || "Failed technical checks",
  });

  return rows;
}
