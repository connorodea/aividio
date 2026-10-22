"use client";

import { useState } from "react";

type Preset = "vertical" | "square" | "landscape";

const BUTTONS: { preset: Preset; label: string }[] = [
  { preset: "vertical", label: "Export vertical (9:16)" },
  { preset: "square", label: "Export square (1:1)" },
  { preset: "landscape", label: "Export landscape (16:9)" },
];

export function ExportButtons({ jobId }: { jobId: string }) {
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
        window.location.assign(newId ? `/jobs/${newId}` : "/");
        return;
      }
      const detail = await res
        .json()
        .then((b) => (b && typeof b.error === "string" ? b.error : ""))
        .catch(() => "");
      setError(detail || `export failed (${res.status})`);
    } catch {
      setError("network error — could not reach the export API");
    } finally {
      setPending(null);
    }
  }

  return (
    <section aria-label="Export" className="space-y-2">
      <h2 className="text-sm font-medium">Export</h2>
      <div className="flex flex-wrap gap-2">
        {BUTTONS.map(({ preset, label }) => (
          <button
            key={preset}
            type="button"
            onClick={() => exportAs(preset)}
            disabled={pending !== null}
            className="rounded bg-sky-600 px-4 py-2 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-60"
          >
            {pending === preset ? "Exporting…" : label}
          </button>
        ))}
      </div>
      {error ? (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      ) : null}
    </section>
  );
}
