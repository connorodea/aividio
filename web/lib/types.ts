export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

/** One stage of the director pipeline (src/video_studio/director/runner.py stage_summary). */
export interface DirectorStage {
  id: string;
  label: string;
  status: "pending" | "running" | "passed" | "failed" | "skipped";
  attempts: number;
  score: number | null;
  threshold: number | null;
  degraded: boolean;
  problems: string[];
  cost_usd: number;
  seconds: number;
}

export interface DirectorSummary {
  pipeline: "director";
  cost_usd: number;
  cap_usd: number;
  degraded: boolean;
  failed: { stage: string; reason: string } | null;
  stages: DirectorStage[];
}

export interface JobResult {
  director?: DirectorSummary;
  width?: number;
  height?: number;
  duration_ms?: number;
  size_bytes?: number;
  captions?: number;
  scenes?: number;
  title?: string;
  language?: string | null;
  caption_language?: string;
  [key: string]: unknown;
}

export interface Job {
  id: string;
  topic: string;
  template?: string;
  kind?: string;
  source_job_id?: string | null;
  source_upload_id?: string | null;
  /** Caption options for an upload job; for a topic job only what the caller set (script, voice, speed). */
  options?: (CaptionOptions & TopicOptions) | TopicOptions | null;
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

/** Choices a topic job was made with (JobOut.options). */
export interface TopicOptions {
  script?: string | null;
  voice?: string | null;
  speed?: number | null;
}

/** Per-job choices for a video made from an upload (POST /v1/jobs `captions`). */
export interface CaptionOptions {
  style: string;
  remove_silences: boolean;
  silence_threshold_ms?: number;
  remove_fillers: boolean;
  zoom: boolean;
  hook_title: boolean;
  hook_text?: string | null;
}

export interface Account {
  plan: string;
  limits: { max_upload_bytes?: number; max_upload_seconds?: number; max_video_seconds: number };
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
