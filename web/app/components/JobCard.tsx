"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { aspectLabel, formatClock, relativeTime } from "@/lib/format";
import type { Template } from "@/lib/templates";
import type { Job } from "@/lib/types";
import { Icon } from "./Icon";
import { TemplateFrame } from "./TemplateFrame";
import { StatusChip } from "./ui";

// Signed links last 15 minutes; cache poster URLs for 10 minutes and evict on playback error.
const POSTER_CACHE_TTL_MS = 10 * 60 * 1000;
const posterCache = new Map<string, { url: string | null; expiresAt: number }>();

function getCachedPoster(jobId: string): { hit: boolean; url: string | null } {
  const entry = posterCache.get(jobId);
  if (!entry) return { hit: false, url: null };
  if (Date.now() >= entry.expiresAt) {
    posterCache.delete(jobId);
    return { hit: false, url: null };
  }
  return { hit: true, url: entry.url };
}

function usePoster(job: Job, enabled: boolean): string | null {
  const [, setFetched] = useState(0);
  const cached = getCachedPoster(job.id);
  useEffect(() => {
    if (!enabled || job.status !== "succeeded" || job.purged_at || getCachedPoster(job.id).hit) return;
    let cancelled = false;
    fetch(`/api/jobs/${job.id}/files`)
      .then((r) => (r.ok ? r.json() : null))
      .then((body: { files?: Record<string, string> } | null) => {
        const url = body?.files?.["output.mp4"] ?? null;
        posterCache.set(job.id, { url, expiresAt: Date.now() + POSTER_CACHE_TTL_MS });
        if (!cancelled) setFetched((n) => n + 1);
      })
      .catch(() =>
        posterCache.set(job.id, { url: null, expiresAt: Date.now() + POSTER_CACHE_TTL_MS }),
      );
    return () => {
      cancelled = true;
    };
  }, [enabled, job.id, job.status, job.purged_at]);
  return cached.url;
}

export function JobCard({ job, template }: { job: Job; template: Template | undefined }) {
  const ref = useRef<HTMLAnchorElement>(null);
  const [visible, setVisible] = useState(false);
  const [videoReady, setVideoReady] = useState(false);
  const [videoFailed, setVideoFailed] = useState(false);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          setVisible(true);
          io.disconnect();
        }
      },
      { rootMargin: "200px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, []);

  const poster = usePoster(job, visible);
  const active = job.status === "queued" || job.status === "running";
  const pct = Math.round(job.progress * 100);
  const aspect = aspectLabel(job.result?.width, job.result?.height);
  const duration = job.result?.duration_ms;

  return (
    <Link
      ref={ref}
      href={`/jobs/${job.id}`}
      data-testid="job-card"
      data-status={job.status}
      className="group block rounded-[18px] p-1.5 -m-1.5 transition-colors hover:bg-surface hover:ring-1 hover:ring-line"
    >
      <TemplateFrame
        templateId={job.template ?? "bold"}
        style={template?.caption_style ?? null}
        text={job.purged_at ? "" : job.topic.length > 48 ? `${job.topic.slice(0, 46)}…` : job.topic}
        className="ring-1 ring-black/5 dark:ring-white/5"
      >
        {poster && !videoFailed ? (
          <video
            muted
            playsInline
            preload="metadata"
            src={`${poster}#t=1`}
            aria-hidden
            tabIndex={-1}
            onLoadedData={() => setVideoReady(true)}
            onError={() => {
              posterCache.delete(job.id);
              setVideoFailed(true);
            }}
            className={`absolute inset-0 size-full bg-black object-contain transition-opacity duration-300 ${videoReady ? "opacity-100" : "opacity-0"}`}
          />
        ) : null}

        <div className="absolute inset-x-2 top-2 z-10 flex items-start justify-between gap-2">
          <StatusChip status={job.status} purged={Boolean(job.purged_at)} />
          {aspect && aspect !== "9:16" ? (
            <span className="rounded-md bg-black/55 px-1.5 py-0.5 text-[11px] font-medium text-white backdrop-blur">
              {aspect}
            </span>
          ) : null}
        </div>

        {job.purged_at ? (
          <div className="absolute inset-0 grid place-items-center bg-black/55 text-center text-xs font-medium text-white/90">
            <span className="flex flex-col items-center gap-1.5 px-3">
              <Icon name="trash" className="size-5" />
              Deleted from server
            </span>
          </div>
        ) : null}

        {active ? (
          <div className="absolute inset-x-2 bottom-2">
            <div className="h-1 overflow-hidden rounded-full bg-white/25">
              <div className="h-full rounded-full bg-accent transition-[width] duration-500" style={{ width: `${pct}%` }} />
            </div>
          </div>
        ) : duration ? (
          <span className="tabular absolute bottom-2 right-2 rounded-md bg-black/60 px-1.5 py-0.5 text-[11px] font-medium text-white backdrop-blur">
            {formatClock(duration)}
          </span>
        ) : null}

        {job.status === "succeeded" && !job.purged_at ? (
          <span className="absolute inset-0 grid place-items-center opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">
            <span className="grid size-12 place-items-center rounded-full bg-black/55 text-white backdrop-blur">
              <Icon name="play" className="ml-0.5 size-5 fill-current" />
            </span>
          </span>
        ) : null}
      </TemplateFrame>
      <div className="px-1 pb-1 pt-3">
        <p className="line-clamp-2 text-sm font-medium leading-snug">{job.topic}</p>
        <p className="mt-1 flex items-center gap-1.5 text-xs text-muted">
          <span>{template?.name ?? job.template ?? "Bold"}</span>
          <span aria-hidden>·</span>
          <time dateTime={job.created_at} suppressHydrationWarning>
            {relativeTime(job.created_at)}
          </time>
        </p>
      </div>
    </Link>
  );
}
