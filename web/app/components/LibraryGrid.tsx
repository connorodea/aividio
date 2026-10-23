"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import type { Template } from "@/lib/templates";
import type { Job, JobStatus } from "@/lib/types";
import { JobCard } from "./JobCard";
import { EmptyState, button } from "./ui";

type Filter = "all" | "ready" | "rendering" | "failed";

const FILTERS: { id: Filter; label: string; match: (s: JobStatus) => boolean }[] = [
  { id: "all", label: "All", match: () => true },
  { id: "ready", label: "Ready", match: (s) => s === "succeeded" },
  { id: "rendering", label: "In progress", match: (s) => s === "queued" || s === "running" },
  { id: "failed", label: "Failed or cancelled", match: (s) => s === "failed" || s === "cancelled" },
];

/** Polls while anything is still rendering so cards move to "Ready" without a reload. */
export function useLiveJobs(initial: Job[], limit?: number): Job[] {
  const [jobs, setJobs] = useState(initial);
  const anyActive = jobs.some((j) => j.status === "queued" || j.status === "running");
  useEffect(() => {
    if (!anyActive) return;
    const t = setInterval(async () => {
      const res = await fetch("/api/jobs").catch(() => null);
      if (res?.ok) {
        const list = (await res.json().catch(() => null)) as Job[] | null;
        if (Array.isArray(list)) setJobs(limit ? list.slice(0, limit) : list);
      }
    }, 3000);
    return () => clearInterval(t);
  }, [anyActive, limit]);
  return jobs;
}

export function LibraryGrid({ initial, templates }: { initial: Job[]; templates: Template[] }) {
  const jobs = useLiveJobs(initial);
  const [filter, setFilter] = useState<Filter>("all");
  const byId = useMemo(() => new Map(templates.map((t) => [t.id, t])), [templates]);
  const counts = useMemo(
    () => Object.fromEntries(FILTERS.map((f) => [f.id, jobs.filter((j) => f.match(j.status)).length])) as Record<Filter, number>,
    [jobs],
  );
  const match = FILTERS.find((f) => f.id === filter)!.match;
  const shown = jobs.filter((j) => match(j.status));

  if (jobs.length === 0) {
    return (
      <EmptyState icon="film" title="No videos yet" action={<Link href="/" className={button.primary}>Create your first video</Link>}>
        Type a topic, pick a look, and your first video is ready in about a minute.
      </EmptyState>
    );
  }

  return (
    <div className="space-y-6">
      <div role="group" aria-label="Filter by status" className="flex flex-wrap gap-2">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            aria-pressed={filter === f.id}
            onClick={() => setFilter(f.id)}
            className={`inline-flex h-9 items-center gap-2 rounded-full px-4 text-sm transition-colors ${
              filter === f.id ? "bg-ink font-medium text-canvas" : "bg-surface text-muted ring-1 ring-line hover:text-ink"
            }`}
          >
            {f.label}
            <span className={`tabular text-xs ${filter === f.id ? "opacity-70" : "text-faint"}`}>{counts[f.id]}</span>
          </button>
        ))}
      </div>

      {shown.length === 0 ? (
        <EmptyState icon="library" title="Nothing here" action={<button type="button" className={button.secondary} onClick={() => setFilter("all")}>Show all videos</button>}>
          No videos match this filter.
        </EmptyState>
      ) : (
        <ul className="grid grid-cols-2 gap-x-4 gap-y-6 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5" aria-label="Videos">
          {shown.map((job) => (
            <li key={job.id}>
              <JobCard job={job} template={byId.get(job.template ?? "bold")} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function RecentStrip({ initial, templates }: { initial: Job[]; templates: Template[] }) {
  const jobs = useLiveJobs(initial, initial.length);
  const byId = useMemo(() => new Map(templates.map((t) => [t.id, t])), [templates]);
  return (
    <ul className="grid grid-cols-2 gap-x-4 gap-y-6 sm:grid-cols-3 lg:grid-cols-5" aria-label="Recent videos">
      {jobs.map((job) => (
        <li key={job.id}>
          <JobCard job={job} template={byId.get(job.template ?? "bold")} />
        </li>
      ))}
    </ul>
  );
}
