"use client";

import { useState } from "react";
import type { Job } from "@/lib/types";

/** Lets the user delete a job's files from the server, but only after confirming they saved the video. */
export function DeleteFromServer({ jobId, onDeleted }: { jobId: string; onDeleted: (job: Job) => void }) {
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function purge() {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/purge`, { method: "POST" });
      if (!res.ok) {
        const body = (await res.json().catch(() => ({}))) as { detail?: string; error?: string };
        setError(body.detail ?? body.error ?? `request failed (${res.status})`);
        return;
      }
      onDeleted((await res.json()) as Job);
    } catch {
      setError("Could not reach the server. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="space-y-2 rounded border border-amber-300 bg-amber-50 p-3 dark:border-amber-700 dark:bg-amber-950/40">
      <h2 className="text-sm font-semibold">Delete from server</h2>
      <p className="text-sm text-slate-600 dark:text-slate-300">
        We do not keep videos after you have them. Download the video first; deleting cannot be undone.
      </p>
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
        I have downloaded and saved this video
      </label>
      {error ? <p role="alert" className="text-sm text-red-700 dark:text-red-400">{error}</p> : null}
      <button
        type="button"
        onClick={purge}
        disabled={!confirmed || busy}
        className="rounded bg-red-700 px-4 py-2 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50"
      >
        {busy ? "Deleting…" : "Delete video from server"}
      </button>
    </section>
  );
}
