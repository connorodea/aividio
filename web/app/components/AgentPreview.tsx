"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import type { AgentOutcome } from "@/lib/agent";
import { button } from "./ui";

export function AgentPreview({ outcome, onCue, canCompose }: {
  outcome?: AgentOutcome;
  onCue: (cue: string) => void;
  canCompose: boolean;
}) {
  const player = useRef<HTMLVideoElement>(null);
  const [src, setSrc] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [ready, setReady] = useState(false);
  const job = outcome?.job_id;

  async function load() {
    if (!job) return;
    setLoading(true);
    setError("");
    try {
      const res = await fetch(`/api/jobs/${job}/files`, { cache: "no-store" });
      if (!res.ok) throw new Error();
      const url = (await res.json()).files?.["output.mp4"];
      if (typeof url !== "string" || !url) throw new Error();
      setSrc(url);
    } catch {
      setError("Preview unavailable. Check the render status or try again.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <section aria-label="Video preview" className="grid overflow-hidden rounded-xl border border-line bg-surface xl:grid-cols-[minmax(0,1fr)_11rem]">
      <div className="grid min-h-48 place-items-center bg-[#09090d] p-3 text-center text-sm text-zinc-300">
        {src ? <video ref={player} src={src} controls playsInline preload="metadata" aria-label="Conversation render"
          className="max-h-[50vh] w-full object-contain" onLoadedMetadata={() => setReady(true)}
          onError={() => { setReady(false); setSrc(""); setError("Playback failed. Reload the preview."); }} />
          : job ? <button type="button" disabled={loading} className={button.secondary} onClick={() => void load()}>{loading ? "Loading preview…" : "Load preview"}</button>
          : <p>Your render will appear here.</p>}
      </div>
      <aside className="space-y-3 p-4 text-sm">
        <h2 className="font-semibold">Preview controls</h2>
        {job ? <Link className="text-accent underline" href={`/jobs/${job}`}>View render</Link> : <p className="text-muted">No render in this conversation.</p>}
        {error && <p role="status" className="text-warn">{error}</p>}
        {ready && job && <button type="button" disabled={!canCompose} className={button.secondary} onClick={() => {
          if (player.current) onCue(`[Render ${job} at ${player.current.currentTime.toFixed(2)}s] `);
        }}>Add time to message</button>}
      </aside>
    </section>
  );
}
