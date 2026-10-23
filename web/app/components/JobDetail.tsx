"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { STATUS_STYLES, type DownloadLinks, type Job } from "@/lib/types";
import { CaptionEditor } from "./CaptionEditor";
import { DeleteFromServer } from "./DeleteFromServer";
import { ExportButtons } from "./ExportButtons";

function Progress({ value }: { value: number }) {
  return (
    <div
      role="progressbar"
      aria-valuenow={Math.round(value * 100)}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-live="polite"
      className="h-3 w-full overflow-hidden rounded bg-slate-200 dark:bg-slate-700"
    >
      <div className="h-full bg-sky-600 transition-all" style={{ width: `${Math.round(value * 100)}%` }} />
    </div>
  );
}

export function JobDetail({ initial }: { initial: Job }) {
  const [job, setJob] = useState(initial);
  const [links, setLinks] = useState<DownloadLinks | null>(null);
  const [error, setError] = useState<string | null>(null);
  const active = job.status === "queued" || job.status === "running";

  const refresh = useCallback(async () => {
    const res = await fetch(`/api/jobs/${job.id}`);
    if (res.ok) setJob(await res.json());
  }, [job.id]);

  useEffect(() => {
    if (!active) return;
    const t = setInterval(refresh, 2000);
    return () => clearInterval(t);
  }, [active, refresh]);

  useEffect(() => {
    if (job.status !== "succeeded" || job.purged_at || links) return;
    (async () => {
      const res = await fetch(`/api/jobs/${job.id}/files`);
      if (res.ok) setLinks(await res.json());
      else setError("could not fetch download links");
    })();
  }, [job.status, job.id, links]);

  async function cancel() {
    await fetch(`/api/jobs/${job.id}/cancel`, { method: "POST" });
    refresh();
  }

  return (
    <section className="space-y-4">
      <p>
        <Link href="/" className="text-sm underline underline-offset-4">← All jobs</Link>
      </p>
      <h1 className="max-w-2xl text-xl font-semibold">{job.topic}</h1>
      <div className="flex items-center gap-3">
        <span className={`rounded px-2 py-0.5 text-xs font-medium ${STATUS_STYLES[job.status]}`}>
          {job.status}
        </span>
        <Progress value={job.progress} />
        <span className="text-sm text-slate-500">{Math.round(job.progress * 100)}%</span>
        <p aria-live="polite" className="text-sm">
          {job.stage ?? ""}
          {job.detail ? ` — ${job.detail}` : ""}
        </p>
      </div>
      {active ? (
        <button
          type="button"
          onClick={cancel}
          className="rounded bg-amber-600 px-4 py-2 text-sm font-medium text-white"
        >
          Cancel job
        </button>
      ) : null}
      {job.error ? (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">{job.error}</p>
      ) : null}
      {error ? <p role="alert" className="text-sm text-red-700 dark:text-red-400">{error}</p> : null}
      {links ? (
        <div className="space-y-3">
          <video
            controls
            preload="metadata"
            src={links.files["output.mp4"]}
            className="mx-auto aspect-[9/16] max-h-[70vh] rounded bg-black"
          />
          <ul className="list-disc pl-6 text-sm">
            <li>
              <a className="underline underline-offset-4" href={links.files["output.mp4"]} download="video.mp4">
                Download video (MP4)
              </a>
            </li>
            <li>
              <a className="underline underline-offset-4" href={links.files["captions.srt"]}>
                captions.srt
              </a>
            </li>
            <li>
              <a className="underline underline-offset-4" href={links.files["timeline.json"]}>
                timeline.json
              </a>
            </li>
          </ul>
          <ExportButtons jobId={job.id} />
          <CaptionEditor jobId={job.id} />
          <DeleteFromServer
            jobId={job.id}
            onDeleted={(updated) => {
              setJob(updated);
              setLinks(null);
            }}
          />
        </div>
      ) : null}
      {job.purged_at ? (
        <p className="text-sm text-slate-600 dark:text-slate-300">
          This video was deleted from the server on {new Date(job.purged_at).toLocaleString()} after you confirmed
          the download.
        </p>
      ) : null}
    </section>
  );
}
