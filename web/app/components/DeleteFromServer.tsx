"use client";

import { useEffect, useRef, useState } from "react";
import type { Job } from "@/lib/types";
import { Icon } from "./Icon";
import { button } from "./ui";

/** Lets the user delete a job's files from the server, but only after confirming they saved the video. */
export function DeleteFromServer({
  jobId,
  onDeleted,
  prompted = false,
}: {
  jobId: string;
  onDeleted: (job: Job) => void;
  /** True right after the user clicked Download: bring this card into view and ask. */
  prompted?: boolean;
}) {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    if (prompted) ref.current?.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [prompted]);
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
    <section
      ref={ref}
      id="delete-from-server"
      aria-labelledby="delete-heading"
      className="space-y-4 rounded-2xl bg-warn-soft/60 p-5 ring-1 ring-warn/25 sm:p-6"
    >
      <div className="flex gap-3">
        <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-warn-soft text-warn">
          <Icon name="trash" className="size-[18px]" />
        </span>
        <div>
          <h2 id="delete-heading" className="text-lg font-semibold">
            Delete from server
          </h2>
          <p className="mt-0.5 text-sm text-muted">
            {prompted
              ? "Download started. Once the file is saved on your device, confirm below and we delete our copy."
              : "We do not keep videos after you have them. Download the video first; deleting cannot be undone."}
          </p>
        </div>
      </div>
      <label className="flex min-h-11 cursor-pointer items-center gap-3 rounded-xl bg-surface px-3 py-3 text-sm ring-1 ring-line">
        <input
          type="checkbox"
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
          className="size-5 accent-[var(--vs-ink)]"
        />
        I have downloaded and saved this video
      </label>
      {error ? (
        <p role="alert" className="text-sm text-danger">
          {error}
        </p>
      ) : null}
      <button type="button" onClick={purge} disabled={!confirmed || busy} className={button.danger}>
        {busy ? "Deleting…" : "Delete video from server"}
      </button>
    </section>
  );
}
