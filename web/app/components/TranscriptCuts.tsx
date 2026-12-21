"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  buildTranscriptCutPayload,
  parseJobTranscript,
  type JobTranscript,
} from "@/lib/acceptance";
import { formatClock } from "@/lib/format";
import type { Job } from "@/lib/types";
import { Icon } from "./Icon";
import { useToast } from "./Toast";
import { Notice, Skeleton, StatusChip, button, card } from "./ui";

function extractError(body: unknown, fallback: string): string {
  const b = body as { detail?: unknown; error?: unknown } | null;
  if (typeof b?.detail === "string" && b.detail.trim()) return b.detail;
  if (typeof b?.error === "string" && b.error.trim()) return b.error;
  if (Array.isArray(b?.detail) && typeof b.detail[0]?.msg === "string") return b.detail[0].msg;
  return fallback;
}

export function TranscriptCuts({ jobId }: { jobId: string }) {
  const notify = useToast();
  const [transcript, setTranscript] = useState<JobTranscript | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  const [removeFillers, setRemoveFillers] = useState(false);
  const [removeSilences, setRemoveSilences] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [cutJob, setCutJob] = useState<Job | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetch(`/api/jobs/${jobId}/transcript`)
      .then(async (res) => {
        if (cancelled) return;
        if (res.status === 409 || res.status === 404) {
          setUnavailable(true);
          setLoading(false);
          return;
        }
        if (!res.ok) {
          setLoadError("The transcript could not be loaded. Refresh the page to try again.");
          setLoading(false);
          return;
        }
        const parsed = parseJobTranscript(await res.json().catch(() => null));
        if (!parsed) {
          setLoadError("The transcript API returned an invalid response.");
        } else {
          setTranscript(parsed);
        }
        setLoading(false);
      })
      .catch(() => {
        if (!cancelled) {
          setLoadError("Could not reach the transcript service.");
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [jobId]);

  const cutActive = cutJob?.status === "queued" || cutJob?.status === "running";
  const pollCutJob = useCallback(async () => {
    if (!cutJob) return;
    const res = await fetch(`/api/jobs/${cutJob.id}`).catch(() => null);
    if (!res?.ok) return;
    const updated = (await res.json().catch(() => null)) as Job | null;
    if (!updated || typeof updated.id !== "string") return;
    setCutJob(updated);
    if (updated.status === "succeeded") {
      notify("Re-rendered video with transcript cuts is ready.", "success");
    }
  }, [cutJob, notify]);

  useEffect(() => {
    if (!cutActive) return;
    const t = setInterval(pollCutJob, 2000);
    return () => clearInterval(t);
  }, [cutActive, pollCutJob]);

  const keptCount = useMemo(
    () => (transcript ? transcript.words.filter((w) => w.kept).length : 0),
    [transcript],
  );

  const validation = useMemo(
    () =>
      transcript
        ? buildTranscriptCutPayload(transcript.words, selected, {
            removeFillers,
            removeSilences,
          })
        : null,
    [transcript, selected, removeFillers, removeSilences],
  );

  function toggleWord(index: number) {
    setSubmitError(null);
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  }

  async function applyCuts() {
    if (!transcript || !validation) return;
    if (!validation.ok) {
      setSubmitError(validation.error);
      return;
    }
    setSubmitting(true);
    setSubmitError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/transcript/cuts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(validation.payload),
      });
      const body = await res.json().catch(() => null);
      if (res.status === 202 && body && typeof (body as { id?: unknown }).id === "string") {
        setCutJob(body as Job);
        notify("Transcript cut queued for re-render.", "success");
        return;
      }
      setSubmitError(extractError(body, `Could not queue transcript cuts (error ${res.status}).`));
    } catch {
      setSubmitError("Could not reach the server. Try again.");
    } finally {
      setSubmitting(false);
    }
  }

  if (unavailable) return null;

  return (
    <section
      aria-labelledby="transcript-cuts-heading"
      data-testid="transcript-cuts-section"
      className={`${card} space-y-4 p-5 sm:p-6`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id="transcript-cuts-heading" className="text-lg font-semibold">
            Edit by transcript
          </h2>
          <p className="mt-0.5 text-sm text-muted">
            Click words to mark them for deletion. Applying cuts renders a new copy with those spans removed.
          </p>
        </div>
        {transcript ? (
          <p className="tabular text-xs text-muted">
            {keptCount} word{keptCount === 1 ? "" : "s"} · {formatClock(transcript.after_duration_ms)}
          </p>
        ) : null}
      </div>

      {loadError ? <Notice title="Transcript unavailable">{loadError}</Notice> : null}

      {loading ? (
        <div className="space-y-2" aria-label="Loading transcript">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-5/6" />
        </div>
      ) : transcript && transcript.words.length === 0 ? (
        <p className="text-sm text-muted">This video has no spoken words in its transcript.</p>
      ) : transcript ? (
        <>
          <div
            role="group"
            aria-label="Transcript words"
            data-testid="transcript-word-list"
            className="flex max-h-[320px] flex-wrap gap-1.5 overflow-y-auto rounded-xl bg-sunken p-3 ring-1 ring-line"
          >
            {transcript.words.map((word) => {
              const isSelected = selected.has(word.index);
              if (!word.kept) {
                return (
                  <span
                    key={word.index}
                    title={`Already removed (${word.removed_reason ?? "cut"}) at ${formatClock(word.start_ms)}`}
                    className="inline-flex items-center rounded-md px-2 py-1 text-sm text-faint line-through"
                  >
                    {word.text}
                  </span>
                );
              }
              return (
                <button
                  key={word.index}
                  type="button"
                  aria-pressed={isSelected}
                  data-word-index={word.index}
                  title={`${formatClock(word.start_ms)}–${formatClock(word.end_ms)} · Click to ${isSelected ? "keep" : "delete"}`}
                  onClick={() => toggleWord(word.index)}
                  className={`inline-flex items-center rounded-md px-2 py-1 text-sm transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                    isSelected
                      ? "bg-danger-soft text-danger line-through ring-1 ring-danger/40"
                      : "bg-surface text-ink ring-1 ring-line hover:bg-raised"
                  }`}
                >
                  {word.text}
                </button>
              );
            })}
          </div>

          <div className="flex flex-wrap items-center gap-4 text-sm text-muted">
            <label htmlFor={`cut-fillers-${jobId}`} className="inline-flex items-center gap-2">
              <input
                id={`cut-fillers-${jobId}`}
                type="checkbox"
                checked={removeFillers}
                onChange={(e) => {
                  setSubmitError(null);
                  setRemoveFillers(e.target.checked);
                }}
                className="size-4 rounded accent-accent"
              />
              Remove filler words
            </label>
            <label htmlFor={`cut-silences-${jobId}`} className="inline-flex items-center gap-2">
              <input
                id={`cut-silences-${jobId}`}
                type="checkbox"
                checked={removeSilences}
                onChange={(e) => {
                  setSubmitError(null);
                  setRemoveSilences(e.target.checked);
                }}
                className="size-4 rounded accent-accent"
              />
              Shorten long pauses
            </label>
          </div>

          {submitError ? (
            <p role="alert" className="text-sm text-danger">
              {submitError}
            </p>
          ) : null}

          <div className="flex flex-wrap items-center gap-3 border-t border-line pt-4">
            <button
              type="button"
              onClick={applyCuts}
              disabled={submitting || !validation?.ok}
              className={button.primary}
            >
              <Icon name="refresh" className="size-4" />
              {submitting ? "Queuing re-render…" : "Delete words & re-render"}
            </button>
            {selected.size > 0 ? (
              <button
                type="button"
                onClick={() => {
                  setSelected(new Set());
                  setSubmitError(null);
                }}
                className={button.ghost}
              >
                Clear selection
              </button>
            ) : null}
            <p className="text-sm text-muted" aria-live="polite">
              {selected.size === 0
                ? "No words marked for deletion"
                : `${selected.size} word${selected.size === 1 ? "" : "s"} marked for deletion`}
            </p>
          </div>

          {cutJob ? (
            <div
              data-testid="transcript-cut-status"
              role="status"
              aria-live="polite"
              className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-sunken px-4 py-3 ring-1 ring-line"
            >
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold text-ink">Re-render status</span>
                  <StatusChip status={cutJob.status} />
                  {cutActive ? (
                    <span className="tabular text-xs text-muted">
                      {Math.round(cutJob.progress * 100)}%
                      {cutJob.stage ? ` · ${cutJob.stage}` : ""}
                    </span>
                  ) : null}
                </div>
                {cutJob.status === "failed" && cutJob.error ? (
                  <p className="text-xs text-danger">{cutJob.error}</p>
                ) : cutJob.status === "succeeded" ? (
                  <p className="text-xs text-muted">Your cut video is ready to watch and download.</p>
                ) : (
                  <p className="text-xs text-muted">Rendering a new copy with the selected words removed.</p>
                )}
              </div>
              <Link href={`/jobs/${cutJob.id}`} className={button.secondary}>
                Open re-rendered video
              </Link>
            </div>
          ) : null}
        </>
      ) : null}
    </section>
  );
}
