export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface JobResult {
  width?: number;
  height?: number;
  duration_ms?: number;
  size_bytes?: number;
  captions?: number;
  scenes?: number;
  title?: string;
  [key: string]: unknown;
}

export interface Job {
  id: string;
  topic: string;
  template?: string;
  source_job_id?: string | null;
  status: JobStatus;
  stage: string | null;
  progress: number;
  detail: string | null;
  attempts: number;
  error: string | null;
  result: JobResult | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  purged_at?: string | null;
}

export interface DownloadLinks {
  expires_in: number;
  files: Record<string, string>;
}

export const STATUS_LABEL: Record<JobStatus, string> = {
  queued: "Queued",
  running: "Rendering",
  succeeded: "Ready",
  failed: "Failed",
  cancelled: "Cancelled",
};

export const STATUS_STYLES: Record<JobStatus, string> = {
  queued: "bg-sunken text-muted ring-line-strong",
  running: "bg-info-soft text-info ring-info/30",
  succeeded: "bg-success-soft text-success ring-success/30",
  failed: "bg-danger-soft text-danger ring-danger/30",
  cancelled: "bg-warn-soft text-warn ring-warn/30",
};

export const ACTIVE_STATUSES: JobStatus[] = ["queued", "running"];
