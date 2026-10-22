"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { STATUS_STYLES, type Job } from "@/lib/types";

function fmt(iso: string): string {
  return new Date(iso).toLocaleString();
}

function Progress({ value }: { value: number }) {
  return (
    <div
      role="progressbar"
      aria-valuenow={Math.round(value * 100)}
      aria-valuemin={0}
      aria-valuemax={100}
      className="h-2 w-24 overflow-hidden rounded bg-slate-200 dark:bg-slate-700"
    >
      <div className="h-full bg-sky-600" style={{ width: `${Math.round(value * 100)}%` }} />
    </div>
  );
}

export function JobsTable({ initial }: { initial: Job[] }) {
  const [jobs, setJobs] = useState(initial);
  useEffect(() => {
    const t = setInterval(async () => {
      const res = await fetch("/api/jobs");
      if (res.ok) setJobs(await res.json());
    }, 2000);
    return () => clearInterval(t);
  }, []);

  return (
    <table className="w-full text-sm">
      <caption className="sr-only">Jobs</caption>
      <thead>
        <tr className="text-left text-xs uppercase text-slate-500">
          <th scope="col" className="py-2">Topic</th>
          <th scope="col" className="py-2">Status</th>
          <th scope="col" className="py-2">Progress</th>
          <th scope="col" className="py-2">Created</th>
          <th scope="col" className="py-2" />
        </tr>
      </thead>
      <tbody aria-live="polite">
        {jobs.map((job) => (
          <tr key={job.id} className="border-t border-slate-200 dark:border-slate-800">
            <td className="max-w-64 truncate py-2">{job.topic}</td>
            <td className="py-2">
              <span className={`rounded px-2 py-0.5 text-xs font-medium ${STATUS_STYLES[job.status]}`}>
                {job.status}
              </span>
            </td>
            <td className="py-2"><Progress value={job.progress} /></td>
            <td className="py-2 whitespace-nowrap">{fmt(job.created_at)}</td>
            <td className="py-2">
              <Link href={`/jobs/${job.id}`} className="underline underline-offset-4">
                View
              </Link>
            </td>
          </tr>
        ))}
        {jobs.length === 0 ? (
          <tr>
            <td colSpan={5} className="py-4 text-slate-500">No jobs yet.</td>
          </tr>
        ) : null}
      </tbody>
    </table>
  );
}
