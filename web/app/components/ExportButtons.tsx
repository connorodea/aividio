"use client";

import { useState } from "react";
import { useToast } from "./Toast";
import { card } from "./ui";

type Preset = "vertical" | "square" | "landscape";

const PRESETS: { preset: Preset; name: string; ratio: string; use: string; box: string }[] = [
  { preset: "vertical", name: "Vertical", ratio: "9:16", use: "Reels, Shorts, TikTok", box: "h-7 w-4" },
  { preset: "square", name: "Square", ratio: "1:1", use: "Feed posts", box: "size-6" },
  { preset: "landscape", name: "Landscape", ratio: "16:9", use: "YouTube, slides", box: "h-4 w-7" },
];

export function ExportButtons({ jobId, current }: { jobId: string; current: string | null }) {
  const notify = useToast();
  const [pending, setPending] = useState<Preset | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function exportAs(preset: Preset) {
    setPending(preset);
    setError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/exports`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset }),
      });
      if (res.status === 202) {
        const body = (await res.json().catch(() => null)) as { id?: string } | null;
        const newId = typeof body?.id === "string" ? body.id : null;
        notify("Export started. It renders as a new video.", "success");
        window.location.assign(newId ? `/jobs/${newId}` : "/library");
        return;
      }
      const detail = await res
        .json()
        .then((b) => (b && typeof b.error === "string" ? b.error : b && typeof b.detail === "string" ? b.detail : ""))
        .catch(() => "");
      setError(detail || `The export could not start (error ${res.status}).`);
    } catch {
      setError("Could not reach the export service. Check your connection and try again.");
    } finally {
      setPending(null);
    }
  }

  return (
    <section aria-labelledby="export-heading" className={`${card} p-5 sm:p-6`}>
      <h2 id="export-heading" className="text-lg font-semibold">
        Export another size
      </h2>
      <p className="mt-0.5 text-sm text-muted">Re-frames the same video. Each export becomes its own video in your library.</p>
      <div className="mt-4 grid gap-2 sm:grid-cols-3">
        {PRESETS.map(({ preset, name, ratio, use, box }) => {
          const isCurrent = current === ratio;
          return (
            <button
              key={preset}
              type="button"
              onClick={() => exportAs(preset)}
              disabled={pending !== null || isCurrent}
              aria-label={`Export ${name.toLowerCase()} (${ratio})`}
              className="flex items-center gap-3 rounded-xl px-3 py-3 text-left ring-1 ring-line-strong transition-colors hover:bg-sunken disabled:cursor-not-allowed disabled:opacity-55 disabled:hover:bg-transparent"
            >
              <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-sunken">
                <span className={`rounded-[3px] border-2 border-current ${box}`} />
              </span>
              <span className="min-w-0">
                <span className="block text-sm font-semibold">
                  {pending === preset ? "Starting…" : name} <span className="font-normal text-muted">{ratio}</span>
                </span>
                <span className="block truncate text-xs text-muted">{isCurrent ? "This video" : use}</span>
              </span>
            </button>
          );
        })}
      </div>
      {error ? (
        <p role="alert" className="mt-3 text-sm text-danger">
          {error}
        </p>
      ) : null}
    </section>
  );
}
