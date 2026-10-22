"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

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
  const [items, setItems] = useState<TimelineItem[]>([]);
  const [edits, setEdits] = useState<Record<number, string>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const res = await fetch(`/api/jobs/${jobId}/timeline`);
      if (cancelled) return;
      if (!res.ok) {
        setError("could not load timeline");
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
        window.location.assign(`/jobs/${body.id ?? ""}`);
        return;
      }
      const body = (await res.json().catch(() => ({}))) as { detail?: string; error?: string };
      setError(body.detail ?? body.error ?? `request failed (${res.status})`);
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return <p className="text-sm text-slate-500">Loading timeline…</p>;
  }

  if (items.length === 0) {
    return <p className="text-sm text-slate-500">No captions in this timeline.</p>;
  }

  return (
    <section className="space-y-4">
      <h2 className="text-lg font-semibold">Edit captions</h2>
      {error ? (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">{error}</p>
      ) : null}
      <ul className="space-y-2">
        {items.map((item, i) => (
          <li key={item.index} className="flex flex-wrap items-center gap-2">
            <span className="w-20 shrink-0 text-xs text-slate-500">{formatTime(item.start_ms)}</span>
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
              className="min-w-0 flex-1 rounded border border-slate-300 px-3 py-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
            />
          </li>
        ))}
      </ul>
      <button
        type="button"
        onClick={save}
        disabled={changed.length === 0 || saving}
        className="rounded bg-sky-600 px-4 py-2 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50"
      >
        Re-render with edits
      </button>
    </section>
  );
}
