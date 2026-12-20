"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { aspectLabel, formatBytes, formatClock, formatDuration, relativeTime } from "@/lib/format";
import type { Template } from "@/lib/templates";
import type { DownloadLinks, Job } from "@/lib/types";
import { CaptionEditor } from "./CaptionEditor";
import { JobClips } from "./ClipsList";
import { DeleteFromServer } from "./DeleteFromServer";
import { ExportButtons } from "./ExportButtons";
import { Icon } from "./Icon";
import { QualityScorecard } from "./QualityScorecard";
import { QualityGates, StageTimeline, stagesFor } from "./StageTimeline";
import { TemplateFrame } from "./TemplateFrame";
import { TranscriptCuts } from "./TranscriptCuts";
import { TranslateCaptions } from "./TranslateCaptions";
import { useToast } from "./Toast";
import { Notice, StatusChip, button, card } from "./ui";

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [active]);
  return now;
}

function Progress({ value }: { value: number }) {
  const pct = Math.round(value * 100);
  return (
    <div
      role="progressbar"
      aria-label="Render progress"
      aria-valuenow={pct}
      aria-valuemin={0}
      aria-valuemax={100}
      className="h-2 w-full overflow-hidden rounded-full bg-sunken"
    >
      <div className="h-full rounded-full bg-accent transition-[width] duration-700 ease-out" style={{ width: `${pct}%` }} />
    </div>
  );
}

function eta(job: Job, now: number): string {
  if (job.status === "queued") return "Waiting for a free worker";
  if (!job.started_at) return "Starting";
  const elapsed = (now - new Date(job.started_at).getTime()) / 1000;
  if (job.progress < 0.04 || elapsed < 3) return "Estimating time left";
  const left = (elapsed * (1 - job.progress)) / job.progress;
  if (left < 5) return "Almost done";
  return `About ${formatDuration(left)} left`;
}

type Failure = {
  title: string;
  /** What to do next. */
  advice: string;
  /** The API's own message when it is written for people; shown in full, not hidden. */
  reason: string | null;
  /** "same": retry the same input. "topic": the input itself was refused; retry from the topic. "none": retry will not help. */
  retry: "same" | "topic" | "none";
};

/** A message written for people (the API's refusals), not a stack trace or exception repr. */
function isReadable(raw: string): boolean {
  return /^[A-Z]/.test(raw) && raw.length <= 600 && !/Traceback|Error\(|Exception|\bat 0x|File "/.test(raw);
}

/** Plain-language summary of a failure and the action that fixes it; the raw message stays available. */
export function describeFailure(job: Job): Failure {
  const stage = stagesFor(job).find((s) => s.id === job.stage)?.label.toLowerCase();
  const raw = job.error ?? "";
  const low = raw.toLowerCase();
  const reason = isReadable(raw) ? raw : null;
  if (job.options?.script && low.includes("medical")) {
    return {
      title: "Your script was refused",
      advice: reason ? "" : "Scripts you write are not fact-checked, so medical scripts are not narrated. Make it from the topic and the script is researched for you.",
      reason,
      retry: "topic",
    };
  }
  if (low.includes("quota") || low.includes("budget") || low.includes("limit reached"))
    return { title: "Your plan's video limit was reached", advice: "Wait for the next period or upgrade the plan in Settings.", reason, retry: "none" };
  if (low.includes("cost cap"))
    return { title: "This video reached its AI cost limit", advice: "Try a shorter or simpler topic.", reason, retry: "same" };
  if (low.startsWith("quality gate"))
    return { title: `Quality check failed at the ${stage ?? "quality"} step`, advice: "The check failed after its retries. Try a more specific topic.", reason, retry: "same" };
  if (low.includes("voicebox"))
    return { title: "Your Voicebox could not narrate this video", advice: "Test the connection in Settings → Integrations, or pick another voice.", reason, retry: "same" };
  if (low.includes("timeout") || low.includes("timed out") || low.includes("worker") || low.includes("lost"))
    return { title: `The ${stage ?? "render"} step was interrupted`, advice: "This is usually temporary. Generate it again.", reason: null, retry: "same" };
  if (reason)
    return { title: stage ? `The ${stage} step stopped` : "The video was not made", advice: "Change what the message names, then generate it again.", reason, retry: "same" };
  return {
    title: stage ? `Something went wrong during the ${stage} step` : "Something went wrong while making this video",
    advice: "This is often temporary. Generate it again with the same settings.",
    reason: null,
    retry: "same",
  };
}

export function JobDetail({ initial, template }: { initial: Job; template: Template | undefined }) {
  const router = useRouter();
  const notify = useToast();
  const [job, setJob] = useState(initial);
  const [links, setLinks] = useState<DownloadLinks | null>(null);
  const [linkError, setLinkError] = useState<string | null>(null);
  const [retrying, setRetrying] = useState(false);
  const [downloaded, setDownloaded] = useState(false);
  const active = job.status === "queued" || job.status === "running";
  const now = useNow(active);

  const refresh = useCallback(async () => {
    const res = await fetch(`/api/jobs/${job.id}`).catch(() => null);
    if (res?.ok) setJob(await res.json());
  }, [job.id]);

  useEffect(() => {
    if (!active) return;
    const t = setInterval(refresh, 2000);
    return () => clearInterval(t);
  }, [active, refresh]);

  useEffect(() => {
    if (job.status === "succeeded" && active === false && initial.status !== "succeeded") {
      notify("Your video is ready.", "success");
    }
    // Only when the status flips while the page is open.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job.status]);

  useEffect(() => {
    if (job.status !== "succeeded" || job.purged_at || links) return;
    (async () => {
      const res = await fetch(`/api/jobs/${job.id}/files`).catch(() => null);
      if (res?.ok) setLinks(await res.json());
      else setLinkError("The download links could not be loaded. Refresh the page to try again.");
    })();
  }, [job.status, job.id, job.purged_at, links]);

  async function cancel() {
    const res = await fetch(`/api/jobs/${job.id}/cancel`, { method: "POST" }).catch(() => null);
    if (res?.ok) notify("Cancelling. The job stops before its next step.", "info");
    else notify("The job could not be cancelled. Try again.", "error");
    refresh();
  }

  /** Queue the same video again with the same choices; `asTopic` drops a refused script. */
  async function retry(asTopic = false) {
    setRetrying(true);
    const o = job.options ?? {};
    try {
      const res = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(
          job.source_upload_id
            ? { source_upload_id: job.source_upload_id, captions: job.options ?? { style: job.template } }
            : {
                topic: job.topic,
                template: job.template ?? "bold",
                ...(o.script && !asTopic ? { script: o.script } : {}),
                ...(o.voice ? { voice: o.voice } : {}),
                ...(typeof o.speed === "number" ? { speed: o.speed } : {}),
              },
        ),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok && typeof body.id === "string") {
        notify("Video queued again.", "success");
        router.push(`/jobs/${body.id}`);
        return;
      }
      notify(typeof body.error === "string" ? body.error : typeof body.detail === "string" ? body.detail : "The video could not be queued.", "error");
    } catch {
      notify("Could not reach the server. Try again.", "error");
    } finally {
      setRetrying(false);
    }
  }

  const failure = job.status === "failed" ? describeFailure(job) : null;
  const r = job.result ?? {};
  const aspect = aspectLabel(r.width, r.height);
  const video = links?.files["output.mp4"];
  const ratio = r.width && r.height ? `${r.width} / ${r.height}` : "9 / 16";

  return (
    <div className="space-y-8">
      <div className="space-y-3">
        <Link href="/library" className="inline-flex items-center gap-1.5 text-sm text-muted hover:text-ink">
          <Icon name="arrowLeft" className="size-4" />
          Library
        </Link>
        <h1 className="max-w-3xl font-display text-[26px] font-semibold leading-tight tracking-[-0.02em] sm:text-[32px]">
          {job.topic}
        </h1>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm text-muted">
          <StatusChip status={job.status} purged={Boolean(job.purged_at)} />
          <span>{template?.name ?? job.template ?? "Bold"}</span>
          {aspect ? <span>{aspect}</span> : null}
          <time dateTime={job.created_at} suppressHydrationWarning>
            Created {relativeTime(job.created_at)}
          </time>
          {job.source_job_id ? (
            <Link href={`/jobs/${job.source_job_id}`} className="underline underline-offset-4 hover:text-ink">
              Made from another video
            </Link>
          ) : null}
        </div>
      </div>

      <div className="grid gap-8 lg:grid-cols-[minmax(0,400px)_minmax(0,1fr)] lg:items-start">
        {/* Player column */}
        {/* On phones a placeholder frame goes below the status, so progress and errors are seen first. */}
        <div className={`lg:sticky lg:top-24 ${video ? "" : "max-lg:order-2"}`}>
          {video ? (
            <video
              controls
              playsInline
              preload="metadata"
              src={video}
              className="mx-auto max-h-[78vh] w-full rounded-[var(--radius-frame)] bg-black shadow-xl shadow-black/15 ring-1 ring-line"
              style={{ aspectRatio: ratio }}
            />
          ) : (
            <TemplateFrame
              templateId={job.template ?? "bold"}
              style={template?.caption_style ?? null}
              text={active || job.purged_at ? "" : job.topic.slice(0, 60)}
              className="mx-auto max-w-[400px] shadow-xl shadow-black/15 max-lg:max-w-[260px]"
            >
              {active ? (
                <div className="absolute inset-0 overflow-hidden">
                  <div className="render-scan absolute inset-x-0 h-1/3 bg-gradient-to-b from-transparent via-white/10 to-transparent" />
                  <div className="absolute inset-0 grid place-items-center text-center text-white">
                    <div>
                      <p className="tabular font-display text-5xl font-semibold tracking-[-0.03em]">
                        {Math.round(job.progress * 100)}%
                      </p>
                      <p className="mt-1 text-sm text-white/75">
                        {job.status === "queued" ? "In the queue" : stagesFor(job).find((s) => s.id === job.stage)?.hint ?? "Starting"}
                      </p>
                    </div>
                  </div>
                </div>
              ) : job.purged_at ? (
                <div className="absolute inset-0 grid place-items-center bg-black/60 text-center text-sm text-white/90">
                  <span className="flex flex-col items-center gap-2 px-6">
                    <Icon name="trash" className="size-6" />
                    Deleted from server
                  </span>
                </div>
              ) : job.status === "failed" || job.status === "cancelled" ? (
                <div className="absolute inset-0 grid place-items-center bg-black/55 text-white">
                  <Icon name={job.status === "failed" ? "alert" : "stop"} className="size-8" />
                </div>
              ) : job.status === "succeeded" && !linkError ? (
                <div className="skeleton absolute inset-0 opacity-30" />
              ) : null}
            </TemplateFrame>
          )}
        </div>

        {/* Actions column */}
        <div className="min-w-0 space-y-6">
          {active ? (
            <section className={`${card} space-y-5 p-5 sm:p-6`} aria-labelledby="progress-heading">
              <div className="flex items-start justify-between gap-4">
                <div>
                  <h2 id="progress-heading" className="text-lg font-semibold">
                    {job.status === "queued" ? "Queued" : "Making your video"}
                  </h2>
                  <p aria-live="polite" className="mt-0.5 text-sm text-muted" suppressHydrationWarning>
                    {eta(job, now)}
                  </p>
                </div>
                <p className="tabular font-display text-2xl font-semibold">{Math.round(job.progress * 100)}%</p>
              </div>
              <Progress value={job.progress} />
              <StageTimeline job={job} />
              <div className="flex flex-wrap items-center gap-3 border-t border-line pt-4">
                <button type="button" onClick={cancel} className={button.secondary}>
                  <Icon name="stop" className="size-4" />
                  Cancel job
                </button>
                <p className="text-sm text-muted">You can leave this page. The video keeps rendering.</p>
              </div>
            </section>
          ) : null}

          {failure ? (
            <section className={`${card} space-y-4 p-5 sm:p-6`} data-testid="job-failure">
              <Notice title={failure.title}>
                {failure.reason ? <p className="font-medium text-ink">{failure.reason}</p> : null}
                {failure.advice ? <p>{failure.advice}</p> : null}
              </Notice>
              <div className="flex flex-wrap gap-3">
                {failure.retry === "topic" ? (
                  <button type="button" onClick={() => retry(true)} disabled={retrying} className={button.primary}>
                    <Icon name="spark" className="size-4" />
                    {retrying ? "Queuing…" : "Make it from the topic"}
                  </button>
                ) : failure.retry === "same" ? (
                  <button type="button" onClick={() => retry()} disabled={retrying} className={button.primary}>
                    <Icon name="refresh" className="size-4" />
                    {retrying ? "Queuing…" : "Generate again"}
                  </button>
                ) : null}
                {failure.title.includes("Voicebox") ? (
                  <Link href="/settings#integrations" className={button.secondary}>
                    Open integrations
                  </Link>
                ) : null}
                <Link href="/" className={button.secondary}>
                  <Icon name="edit" className="size-4" />
                  Start a new video
                </Link>
              </div>
              <StageTimeline job={job} />
              {job.result?.director ? <QualityGates summary={job.result.director} /> : null}
              {job.error && !failure.reason ? (
                <details className="rounded-lg bg-sunken px-3 py-2 text-sm">
                  <summary className="cursor-pointer text-muted">Technical details</summary>
                  <p className="mt-2 break-words font-mono text-xs text-ink/80">{job.error}</p>
                </details>
              ) : null}
            </section>
          ) : null}

          {job.status === "cancelled" ? (
            <section className={`${card} space-y-4 p-5 sm:p-6`}>
              <Notice tone="warn" title="This job was cancelled">
                Nothing was rendered. Start it again whenever you are ready.
              </Notice>
              <button type="button" onClick={() => retry()} disabled={retrying} className={button.primary}>
                <Icon name="refresh" className="size-4" />
                {retrying ? "Queuing…" : "Generate again"}
              </button>
            </section>
          ) : null}

          {linkError ? <Notice>{linkError}</Notice> : null}

          {links ? (
            <>
              <section className={`${card} p-5 sm:p-6`} aria-labelledby="download-heading">
                <h2 id="download-heading" className="sr-only">
                  Download
                </h2>
                <div className="flex flex-wrap items-center gap-3">
                  <a
                    href={links.files["output.mp4"]}
                    download="video.mp4"
                    onClick={() => setDownloaded(true)}
                    className={`${button.primary} grow sm:grow-0`}
                  >
                    <Icon name="download" className="size-[18px]" />
                    Download MP4
                  </a>
                  <p className="text-sm text-muted">Links stay valid for {Math.round(links.expires_in / 60)} minutes.</p>
                </div>
                <dl className="mt-5 grid grid-cols-2 gap-4 border-t border-line pt-5 sm:grid-cols-4">
                  {[
                    ["Length", r.duration_ms ? formatClock(r.duration_ms) : "—"],
                    ["Size", formatBytes(r.size_bytes)],
                    ["Resolution", r.width && r.height ? `${r.width}×${r.height}` : "—"],
                    ["Scenes", r.scenes !== undefined ? String(r.scenes) : "—"],
                  ].map(([k, v]) => (
                    <div key={k}>
                      <dt className="text-xs text-muted">{k}</dt>
                      <dd className="tabular mt-0.5 font-semibold">{v}</dd>
                    </div>
                  ))}
                </dl>
                <ul className="mt-5 grid gap-2 sm:grid-cols-2">
                  {[
                    { name: "captions.srt", label: "Captions", note: "SRT subtitles" },
                    { name: "timeline.json", label: "Timeline", note: "Scenes and caption timing" },
                    { name: "metadata.json", label: "Title and hashtags", note: "For posting" },
                    { name: "cover.jpg", label: "Cover image", note: "Thumbnail" },
                  ].map((f) =>
                    links.files[f.name] ? (
                      <li key={f.name}>
                        <a
                          href={links.files[f.name]}
                          className="flex items-center gap-3 rounded-xl bg-sunken px-3 py-2.5 text-sm hover:ring-1 hover:ring-line-strong"
                        >
                          <Icon name="file" className="size-5 text-muted" />
                          <span className="min-w-0 flex-1">
                            <span className="block font-medium">{f.label}</span>
                            <span className="block truncate font-mono text-xs text-muted">{f.name}</span>
                          </span>
                          <Icon name="download" className="size-4 text-muted" />
                        </a>
                      </li>
                    ) : null,
                  )}
                </ul>
              </section>

              {r.director ? (
                <section className={`${card} p-5 sm:p-6`}>
                  <QualityGates summary={r.director} />
                </section>
              ) : null}

              <TranslateCaptions
                jobId={job.id}
                current={job.result?.caption_language ?? job.result?.language ?? null}
              />

              {job.source_upload_id ? null : (
                <>
                  <ExportButtons jobId={job.id} current={aspect} />
                  <CaptionEditor jobId={job.id} />
                </>
              )}
              <DeleteFromServer
                jobId={job.id}
                prompted={downloaded}
                onDeleted={(updated) => {
                  setJob(updated);
                  setLinks(null);
                  notify("Video deleted from the server.", "success");
                }}
              />
            </>
          ) : null}

          {job.status === "succeeded" && !job.purged_at ? (
            <>
              <QualityScorecard jobId={job.id} />
              {job.source_upload_id ? <TranscriptCuts jobId={job.id} /> : null}
            </>
          ) : null}

          {job.source_upload_id ? (
            <JobClips
              uploadId={job.source_upload_id}
              currentJobId={job.id}
              showEmpty={job.kind === "magic_clip"}
            />
          ) : null}

          {job.purged_at ? (
            <Notice tone="info" icon="trash" title="Files removed">
              This video was deleted from the server on {new Date(job.purged_at).toLocaleString()} after you confirmed
              the download.
            </Notice>
          ) : null}
        </div>
      </div>
    </div>
  );
}
