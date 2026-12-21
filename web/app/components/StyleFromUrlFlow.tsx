"use client";

import { useCallback, useEffect, useState } from "react";
import { Notice, button, card, input } from "./ui";

type StageState = {
  stage: string;
  status: string;
  detail?: string | null;
  error?: string | null;
  resumed_from_cache?: boolean;
};

type CaptionStyleDraft = {
  font_size: number;
  text_color: string;
  stroke_color: string;
  stroke_width: number;
  box_color: string | null;
  max_width_ratio: number;
  y_ratio: number;
};

type TemplateDraft = {
  id: string;
  name: string;
  description: string;
  caption_style: CaptionStyleDraft;
  motion_pattern: string[];
  words_per_caption: number;
  tts_words_per_minute: number;
  tail_ms: number;
  transition: string;
  voice?: string | null;
};

type StoryboardSlot = {
  index: number;
  role: string;
  label: string;
  start_s: number;
  duration_s: number;
  target_shots: number;
  motion: string;
  overlay_types: string[];
  audio_cues: string[];
};

type FieldCitation = {
  field: string;
  value: unknown;
  source_metric: string | null;
  rule: string;
  is_default: boolean;
  flagged_reason?: string | null;
};

type StyleJob = {
  id: string;
  status: string;
  completeness: "full" | "partial";
  current_stage: string | null;
  progress: number;
  source_url: string;
  platform: string;
  fallback_reason?: string | null;
  error?: string | null;
  stages: Record<string, StageState>;
  template_draft: TemplateDraft | null;
  storyboard_skeleton: StoryboardSlot[] | null;
  field_citations: FieldCitation[] | null;
  unmeasured_defaults: string[];
  saved_template_id: string | null;
  preview_url: string | null;
  sample_video_url: string | null;
};

type StyleReport = {
  summary?: string;
  measured_profile?: {
    geometry?: { width?: number; height?: number; aspect_ratio?: string; fps?: number; duration_s?: number; measured?: boolean };
    pacing?: { cuts_per_min?: number; cut_count?: number; shot_lengths?: { median?: number }; measured?: boolean };
    narration?: { wpm?: number; word_count?: number; measured?: boolean };
    audio?: { bpm?: number; music_energy_label?: string; ducking_detected?: boolean; sfx_density?: string; measured?: boolean };
    color?: { palette_hexes?: string[]; grade_label?: string; measured?: boolean };
    hook?: { hook_pattern?: string; first_3s_cuts?: number; first_10s_cuts?: number };
    cta?: { detected?: boolean; placement?: string; text?: string | null };
  };
  report_markdown?: string;
};

const STAGES = ["fetch", "analyze", "synthesize", "preview"] as const;
const TRANSITIONS = ["fade", "fadeblack", "fadewhite", "dissolve", "smoothup", "smoothleft", "wipeleft", "pixelize", "hblur"] as const;

export function StyleFromUrlFlow() {
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [job, setJob] = useState<StyleJob | null>(null);
  const [report, setReport] = useState<StyleReport | null>(null);
  const [draft, setDraft] = useState<TemplateDraft | null>(null);
  const [busy, setBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const [previewBust, setPreviewBust] = useState(0);

  const loadReport = useCallback(async (id: string) => {
    const res = await fetch(`/api/templates/from-url/${id}/report`);
    if (res.ok) {
      const data = (await res.json()) as StyleReport;
      setReport(data);
    }
  }, []);

  useEffect(() => {
    if (!job || ["succeeded", "failed", "cancelled"].includes(job.status)) return;
    const timer = window.setInterval(async () => {
      const res = await fetch(`/api/templates/from-url/${job.id}`);
      if (!res.ok) return;
      const next = (await res.json()) as StyleJob;
      setJob(next);
      if (next.template_draft) setDraft(next.template_draft);
      if (next.status === "succeeded") {
        setPreviewBust((n) => n + 1);
        void loadReport(next.id);
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [job, loadReport]);

  const handleStart = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setSavedNotice(null);
    setReport(null);
    setBusy(true);
    try {
      const res = await fetch("/api/templates/from-url", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: url.trim(), name: name.trim() || undefined }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.detail || data?.error?.message || data?.error || "Failed to start analysis");
        return;
      }
      const created = data as StyleJob;
      setJob(created);
      if (created.template_draft) setDraft(created.template_draft);
      if (created.status === "succeeded") {
        setPreviewBust((n) => n + 1);
        await loadReport(created.id);
      }
    } finally {
      setBusy(false);
    }
  };

  const handleUpdateDraft = async () => {
    if (!job || !draft) return;
    setError(null);
    setSavedNotice(null);
    setSaving(true);
    try {
      const res = await fetch(`/api/templates/from-url/${job.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: draft.id,
          name: draft.name,
          description: draft.description,
          caption_style: draft.caption_style,
          motion_pattern: draft.motion_pattern,
          words_per_caption: draft.words_per_caption,
          tts_words_per_minute: draft.tts_words_per_minute,
          tail_ms: draft.tail_ms,
          transition: draft.transition,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.detail || data?.error?.message || "Failed to update template draft");
        return;
      }
      const updated = data as StyleJob;
      setJob(updated);
      if (updated.template_draft) setDraft(updated.template_draft);
      setPreviewBust((n) => n + 1);
      setSavedNotice("Draft updated and preview regenerated.");
    } finally {
      setSaving(false);
    }
  };

  const handleSaveTemplate = async () => {
    if (!job || !draft) return;
    setError(null);
    setSavedNotice(null);
    setSaving(true);
    try {
      const res = await fetch(`/api/templates/from-url/${job.id}/save`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: draft.id, name: draft.name, description: draft.description, overwrite: true }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.detail || data?.error?.message || "Failed to save custom template");
        return;
      }
      setSavedNotice(`Saved custom template "${data.saved_template_id}" to your catalog.`);
      setJob((prev) => (prev ? { ...prev, saved_template_id: data.saved_template_id } : prev));
    } finally {
      setSaving(false);
    }
  };

  const handleRerun = async (fromStage: (typeof STAGES)[number]) => {
    if (!job) return;
    setError(null);
    setSavedNotice(null);
    const res = await fetch(`/api/templates/from-url/${job.id}/rerun`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ from_stage: fromStage }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setError(data?.detail || data?.error?.message || "Failed to re-run analysis");
      return;
    }
    setJob(data as StyleJob);
  };

  const mp = report?.measured_profile;
  const palette = mp?.color?.palette_hexes ?? [];

  return (
    <div className="space-y-6">
      <form onSubmit={handleStart} className={`${card} space-y-4 p-5 sm:p-6`}>
        <div className="grid gap-4 md:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
          <label className="block space-y-1.5">
            <span className="text-xs font-medium text-muted">Reference video URL</span>
            <input
              type="url"
              required
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://www.youtube.com/watch?v=..."
              className={input}
            />
          </label>
          <label className="block space-y-1.5">
            <span className="text-xs font-medium text-muted">Template name (optional)</span>
            <input
              type="text"
              maxLength={64}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. Fast Hook Explainer"
              className={input}
            />
          </label>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-xs text-muted">
            Analysis-only download with automatic TTL cleanup. Reference media is never used as render footage.
          </p>
          <button type="submit" disabled={busy} className={button.primary}>
            {busy ? "Starting…" : "Extract Style Template"}
          </button>
        </div>
      </form>

      {error ? <Notice tone="danger" title="Style extraction error">{error}</Notice> : null}
      {savedNotice ? <Notice tone="success" title="Saved">{savedNotice}</Notice> : null}

      {job ? (
        <section className={`${card} space-y-4 p-5 sm:p-6`}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className="font-semibold text-ink">Pipeline Progress ({Math.round(job.progress * 100)}%)</h2>
              <p className="text-xs text-muted">
                Status: <span className="font-medium text-ink">{job.status}</span> · Completeness:{" "}
                <span className="font-medium text-ink">{job.completeness}</span>
                {job.saved_template_id ? ` · Saved as ${job.saved_template_id}` : ""}
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={() => handleRerun("fetch")} className={button.secondary}>
                Re-run full
              </button>
              <button type="button" onClick={() => handleRerun("synthesize")} className={button.ghost}>
                Re-synthesize
              </button>
            </div>
          </div>

          {job.completeness === "partial" && job.fallback_reason ? (
            <Notice tone="warn" title="Partial profile fallback">
              {job.fallback_reason}. Unmeasured fields are kept at canonical defaults and flagged below.
            </Notice>
          ) : null}

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            {STAGES.map((st) => {
              const info = job.stages?.[st];
              const stStatus = info?.status ?? "pending";
              return (
                <div key={st} className="rounded-lg border border-line bg-raised p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold uppercase tracking-wide text-ink">{st}</span>
                    <span className="text-[11px] font-medium text-muted">{stStatus}</span>
                  </div>
                  <p className="mt-1 line-clamp-2 text-xs text-muted">{info?.detail || info?.error || "Waiting…"}</p>
                </div>
              );
            })}
          </div>
        </section>
      ) : null}

      {job && draft ? (
        <div className="grid gap-6 lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)]">
          <section className={`${card} space-y-5 p-5 sm:p-6`}>
            <h2 className="font-semibold text-ink">Edit Custom Template Draft</h2>

            <div className="grid gap-4 sm:grid-cols-2">
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Template slug ID</span>
                <input
                  className={input}
                  value={draft.id}
                  onChange={(e) => setDraft({ ...draft, id: e.target.value })}
                />
              </label>
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Display name</span>
                <input
                  className={input}
                  value={draft.name}
                  onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                />
              </label>
            </div>

            <label className="block space-y-1">
              <span className="text-xs font-medium text-muted">Description</span>
              <textarea
                rows={2}
                className={input}
                value={draft.description}
                onChange={(e) => setDraft({ ...draft, description: e.target.value })}
              />
            </label>

            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Text color</span>
                <input
                  className={input}
                  value={draft.caption_style.text_color}
                  onChange={(e) =>
                    setDraft({ ...draft, caption_style: { ...draft.caption_style, text_color: e.target.value } })
                  }
                />
              </label>
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Font size (px)</span>
                <input
                  type="number"
                  min={16}
                  max={200}
                  className={input}
                  value={draft.caption_style.font_size}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      caption_style: { ...draft.caption_style, font_size: Number(e.target.value) || 68 },
                    })
                  }
                />
              </label>
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Caption Y ratio</span>
                <input
                  type="number"
                  step="0.02"
                  min={0.1}
                  max={0.95}
                  className={input}
                  value={draft.caption_style.y_ratio}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      caption_style: { ...draft.caption_style, y_ratio: Number(e.target.value) || 0.72 },
                    })
                  }
                />
              </label>
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Words / caption</span>
                <input
                  type="number"
                  min={2}
                  max={6}
                  className={input}
                  value={draft.words_per_caption}
                  onChange={(e) => setDraft({ ...draft, words_per_caption: Number(e.target.value) || 4 })}
                />
              </label>
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Narration WPM</span>
                <input
                  type="number"
                  min={130}
                  max={200}
                  className={input}
                  value={draft.tts_words_per_minute}
                  onChange={(e) => setDraft({ ...draft, tts_words_per_minute: Number(e.target.value) || 165 })}
                />
              </label>
              <label className="block space-y-1">
                <span className="text-xs font-medium text-muted">Transition</span>
                <select
                  className={input}
                  value={draft.transition}
                  onChange={(e) => setDraft({ ...draft, transition: e.target.value })}
                >
                  {TRANSITIONS.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            {job.unmeasured_defaults?.length ? (
              <p className="text-xs text-muted">
                Unmeasured defaults flagged:{" "}
                <span className="font-mono text-ink">{job.unmeasured_defaults.join(", ")}</span>
              </p>
            ) : null}

            <div className="flex flex-wrap gap-3">
              <button type="button" disabled={saving} onClick={handleUpdateDraft} className={button.secondary}>
                Apply edits & refresh preview
              </button>
              <button type="button" disabled={saving} onClick={handleSaveTemplate} className={button.primary}>
                Save as Custom Template
              </button>
            </div>
          </section>

          <section className={`${card} space-y-4 p-5 sm:p-6`}>
            <h2 className="font-semibold text-ink">Measured Report & Previews</h2>

            {palette.length > 0 ? (
              <div className="space-y-1.5">
                <p className="text-xs font-medium text-muted">Color palette ({mp?.color?.grade_label ?? "measured"})</p>
                <div className="flex flex-wrap gap-2">
                  {palette.map((hex) => (
                    <span
                      key={hex}
                      className="inline-flex items-center gap-1.5 rounded-md border border-line px-2 py-1 font-mono text-xs"
                    >
                      <span className="size-3 rounded-xs border border-line" style={{ backgroundColor: hex }} />
                      {hex}
                    </span>
                  ))}
                </div>
              </div>
            ) : null}

            <dl className="grid grid-cols-2 gap-2 text-xs">
              <div className="rounded-lg bg-raised p-2.5">
                <dt className="text-muted">Pacing</dt>
                <dd className="font-semibold text-ink">
                  {mp?.pacing?.measured ? `${mp.pacing.cuts_per_min} cuts/min` : "Unmeasured"}
                </dd>
              </div>
              <div className="rounded-lg bg-raised p-2.5">
                <dt className="text-muted">Audio BPM</dt>
                <dd className="font-semibold text-ink">
                  {mp?.audio?.bpm ? `${mp.audio.bpm} BPM` : "Unmeasured"}
                </dd>
              </div>
              <div className="rounded-lg bg-raised p-2.5">
                <dt className="text-muted">Narration</dt>
                <dd className="font-semibold text-ink">
                  {mp?.narration?.measured ? `${mp.narration.wpm} WPM` : "Unmeasured"}
                </dd>
              </div>
              <div className="rounded-lg bg-raised p-2.5">
                <dt className="text-muted">Hook / CTA</dt>
                <dd className="font-semibold text-ink">
                  {mp?.hook?.hook_pattern ?? "—"} / {mp?.cta?.placement ?? "none"}
                </dd>
              </div>
            </dl>

            <div className="grid grid-cols-2 gap-3">
              {job.preview_url ? (
                <div className="space-y-1">
                  <p className="text-xs text-muted">Preview frame</p>
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img
                    src={`/api/templates/from-url/${job.id}/preview?kind=png&v=${previewBust}`}
                    alt="Synthesized template preview frame"
                    className="w-full rounded-lg border border-line object-cover"
                  />
                </div>
              ) : null}
              {job.sample_video_url ? (
                <div className="space-y-1">
                  <p className="text-xs text-muted">12 s placeholder sample</p>
                  <video
                    controls
                    playsInline
                    src={`/api/templates/from-url/${job.id}/preview?kind=mp4&v=${previewBust}`}
                    className="w-full rounded-lg border border-line"
                  />
                </div>
              ) : null}
            </div>

            {job.storyboard_skeleton?.length ? (
              <div className="space-y-1.5">
                <p className="text-xs font-medium text-muted">Storyboard skeleton</p>
                <div className="space-y-1 text-xs">
                  {job.storyboard_skeleton.map((slot) => (
                    <div key={slot.index} className="flex items-center justify-between rounded-md bg-raised px-2.5 py-1.5">
                      <span className="font-medium text-ink">
                        {slot.index + 1}. [{slot.role}] {slot.label}
                      </span>
                      <span className="font-mono text-muted">
                        {slot.duration_s}s · {slot.motion}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            ) : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
