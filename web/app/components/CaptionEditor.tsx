"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Icon } from "./Icon";
import { Skeleton, button, card } from "./ui";

type RawItem = { type: string; start_ms: number; duration_ms: number; text?: string };
// `index` is the caption's position in start order, which is how the API addresses captions.
type TimelineItem = { index: number; start_ms: number; duration_ms: number; text: string };

function formatTime(ms: number): string {
  const totalSeconds = ms / 1000;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds - minutes * 60;
  return `${minutes}:${seconds.toFixed(1).padStart(4, "0")}`;
}

export function CaptionEditor({ jobId }: { jobId: string }) {
  const router = useRouter();
  const [items, setItems] = useState<TimelineItem[]>([]);
  const [edits, setEdits] = useState<Record<number, string>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const res = await fetch(`/api/jobs/${jobId}/timeline`).catch(() => null);
      if (cancelled) return;
      if (!res?.ok) {
        setError("The captions could not be loaded. Refresh the page to try again.");
        setLoading(false);
        return;
      }
      const timeline = (await res.json()) as { items?: RawItem[] };
      setItems(
        (timeline.items ?? [])
          .filter((i) => i.type === "caption")
          .sort((a, b) => a.start_ms - b.start_ms)
          .map((i, index) => ({ index, start_ms: i.start_ms, duration_ms: i.duration_ms, text: i.text ?? "" })),
      );
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, [jobId]);

  const changed = useMemo(
    () =>
      items
        .filter((item) => item.index in edits && edits[item.index] !== item.text)
        .map((item) => ({ index: item.index, text: edits[item.index] })),
    [items, edits],
  );

  const onTextChange = useCallback((index: number, text: string) => {
    setEdits((prev) => ({ ...prev, [index]: text }));
  }, []);

  async function save() {
    setSaving(true);
    setError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/edits`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ captions: changed }),
      });
      if (res.status === 202) {
        const body = (await res.json()) as { id?: string };
        router.push(`/jobs/${body.id ?? ""}`);
        return;
      }
      const body = (await res.json().catch(() => ({}))) as { detail?: string; error?: string };
      setError(body.detail ?? body.error ?? `The edit could not be saved (error ${res.status}).`);
    } catch {
      setError("Could not reach the server. Try again.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <section aria-labelledby="captions-heading" className={`${card} p-5 sm:p-6`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id="captions-heading" className="text-lg font-semibold">
            Edit captions
          </h2>
          <p className="mt-0.5 text-sm text-muted">Fix a word or a name. Saving renders a new copy with your changes.</p>
        </div>
      </div>

      {error ? (
        <p role="alert" className="mt-3 text-sm text-danger">
          {error}
        </p>
      ) : null}

      {loading ? (
        <div className="mt-4 space-y-2" aria-label="Loading captions">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-10 w-full" />
          ))}
        </div>
      ) : items.length === 0 && !error ? (
        <p className="mt-4 text-sm text-muted">This video has no captions to edit.</p>
      ) : (
        <ul className="mt-4 max-h-[420px] space-y-1.5 overflow-y-auto pr-1">
          {items.map((item, i) => {
            const dirty = item.index in edits && edits[item.index] !== item.text;
            return (
              <li key={item.index} className="flex items-center gap-3">
                <span className="tabular w-12 shrink-0 text-right font-mono text-xs text-muted">{formatTime(item.start_ms)}</span>
                <label className="sr-only" htmlFor={`caption-${item.index}`}>
                  {`Caption ${i + 1}`}
                </label>
                <input
                  id={`caption-${item.index}`}
                  type="text"
                  defaultValue={item.text}
                  maxLength={200}
                  onChange={(e) => onTextChange(item.index, e.target.value)}
                  aria-label={`Caption ${i + 1}`}
                  className={`min-w-0 flex-1 rounded-lg px-3 py-2 text-sm text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                    dirty ? "bg-accent/15 ring-1 ring-accent" : "bg-sunken"
                  }`}
                />
              </li>
            );
          })}
        </ul>
      )}

      {items.length > 0 ? (
        <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-line pt-4">
          <button type="button" onClick={save} disabled={changed.length === 0 || saving} className={button.secondary}>
            <Icon name="refresh" className="size-4" />
            {saving ? "Saving…" : "Re-render with edits"}
          </button>
          <p className="text-sm text-muted" aria-live="polite">
            {changed.length === 0 ? "No changes yet" : `${changed.length} caption${changed.length === 1 ? "" : "s"} changed`}
          </p>
        </div>
      ) : null}
    </section>
  );
}
