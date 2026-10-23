export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface Job {
  id: string;
  topic: string;
  status: JobStatus;
  stage: string | null;
  progress: number;
  detail: string | null;
  attempts: number;
  error: string | null;
  result: Record<string, unknown> | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  purged_at?: string | null;
}

export interface DownloadLinks {
  expires_in: number;
  files: Record<string, string>;
}

export const STATUS_STYLES: Record<JobStatus, string> = {
  queued: "bg-slate-200 text-slate-800 dark:bg-slate-700 dark:text-slate-200",
  running: "bg-sky-200 text-sky-900 dark:bg-sky-900 dark:text-sky-200",
  succeeded: "bg-green-200 text-green-900 dark:bg-green-900 dark:text-green-200",
  failed: "bg-red-200 text-red-900 dark:bg-red-900 dark:text-red-200",
  cancelled: "bg-amber-200 text-amber-900 dark:bg-amber-900 dark:text-amber-200",
};
