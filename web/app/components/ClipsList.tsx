"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { parseMagicClipsList, sortClipsByScore, type MagicClipJob } from "@/lib/acceptance";
import { formatClock } from "@/lib/format";
import { Icon } from "./Icon";
import { EmptyState, Notice, Skeleton, StatusChip, button, card } from "./ui";

type DownloadState = { url: string | null; loading: boolean; error: boolean };

function ClipDownloadLink({ clip }: { clip: MagicClipJob }) {
  const [dl, setDl] = useState<DownloadState>({ url: null, loading: clip.status === "succeeded", error: false });

  useEffect(() => {
    if (clip.status !== "succeeded") return;
    let cancelled = false;
    fetch(`/api/jobs/${clip.job_id}/files`)
      .then((res) => (res.ok ? res.json() : null))
      .then((body: { files?: Record<string, string> } | null) => {
        if (cancelled) return;
        const url = body?.files?.["output.mp4"] ?? null;
        setDl({ url, loading: false, error: !url });
      })
      .catch(() => {
        if (!cancelled) setDl({ url: null, loading: false, error: true });
      });
    return () => {
      cancelled = true;
    };
  }, [clip.job_id, clip.status]);

  if (clip.status === "queued" || clip.status === "running") {
    return (
      <span className="tabular text-xs text-muted">
        {clip.status === "queued" ? "Queued" : `${Math.round(clip.progress * 100)}%`}
      </span>
    );
  }
  if (clip.status !== "succeeded") {
    return (
      <Link href={`/jobs/${clip.job_id}`} className={button.ghost}>
        Inspect
      </Link>
    );
  }
  if (dl.loading) {
    return <Skeleton className="h-10 w-32" />;
  }
  if (dl.url) {
    return (
      <a
        href={dl.url}
        download={`clip-${clip.clip_index}.mp4`}
        data-testid={`clip-download-${clip.job_id}`}
        className={button.secondary}
      >
        <Icon name="download" className="size-4" />
        Download MP4
      </a>
    );
  }
  return (
    <Link href={`/jobs/${clip.job_id}`} className={button.secondary}>
      Open clip
    </Link>
  );
}

function ClipRow({ clip, rank, highlighted = false }: { clip: MagicClipJob; rank: number; highlighted?: boolean }) {
  return (
    <li
      data-testid="clip-row"
      data-clip-score={clip.score}
      className={`flex flex-col gap-4 rounded-xl p-4 ring-1 sm:flex-row sm:items-start sm:justify-between ${
        highlighted ? "bg-accent/5 ring-accent/40" : "bg-surface ring-line"
      }`}
    >
      <div className="min-w-0 flex-1 space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="tabular inline-flex size-6 items-center justify-center rounded-md bg-sunken font-mono text-xs font-semibold text-muted">
            #{rank}
          </span>
          <Link
            href={`/jobs/${clip.job_id}`}
            className="truncate text-base font-semibold text-ink hover:underline underline-offset-4"
          >
            {clip.title}
          </Link>
          <StatusChip status={clip.status} />
          {highlighted ? (
            <span className="rounded-full bg-accent/15 px-2 py-0.5 text-xs font-medium text-accent">
              Current clip
            </span>
          ) : null}
        </div>

        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted">
          <span
            data-testid="clip-score"
            className="tabular inline-flex items-center gap-1 rounded-full bg-sunken px-2.5 py-0.5 font-semibold text-ink ring-1 ring-line"
          >
            Score {clip.score.toFixed(2)}
          </span>
          {clip.virality.total > 0 ? (
            <span className="tabular">Virality {clip.virality.total}/100</span>
          ) : null}
          <span className="tabular font-mono">
            {formatClock(clip.start_ms)}–{formatClock(clip.end_ms)}
          </span>
          <span className="tabular">{clip.render_seconds}s</span>
        </div>

        {clip.reasons.length > 0 ? (
          <ul className="flex flex-wrap gap-1.5" aria-label="Clip scoring reasons" data-testid="clip-reasons">
            {clip.reasons.map((reason, idx) => (
              <li
                key={`${idx}-${reason}`}
                className="rounded-md bg-sunken px-2 py-0.5 text-xs text-muted ring-1 ring-line"
              >
                {reason}
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-xs text-faint">No scoring reasons recorded.</p>
        )}

        {clip.hook_preview ? (
          <p className="line-clamp-2 text-sm text-muted">&ldquo;{clip.hook_preview}&rdquo;</p>
        ) : null}
      </div>

      <div className="flex shrink-0 flex-wrap items-center gap-2 sm:flex-col sm:items-end">
        <ClipDownloadLink clip={clip} />
        <Link href={`/jobs/${clip.job_id}`} className="text-xs text-muted underline underline-offset-4 hover:text-ink">
          View job
        </Link>
      </div>
    </li>
  );
}

/** Full-page Magic Clips list (GET /v1/clips, sorted by score descending). */
export function ClipsList({ initial }: { initial: MagicClipJob[] }) {
  const sorted = sortClipsByScore(initial);
  if (sorted.length === 0) {
    return (
      <EmptyState
        icon="film"
        title="No clips yet"
        action={
          <Link href="/" className={button.primary}>
            Upload a video
          </Link>
        }
      >
        Generate Magic Clips from a long video upload to see scored vertical shorts ranked highest first.
      </EmptyState>
    );
  }

  return (
    <ul className="space-y-3" aria-label="Scored clips" data-testid="clips-list">
      {sorted.map((clip, i) => (
        <ClipRow key={clip.job_id} clip={clip} rank={i + 1} />
      ))}
    </ul>
  );
}

/** Embedded job-page clips section showing clips for the job's upload sorted by score. */
export function JobClips({
  uploadId,
  currentJobId,
  showEmpty = false,
}: {
  uploadId: string;
  currentJobId: string;
  showEmpty?: boolean;
}) {
  const [clips, setClips] = useState<MagicClipJob[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    fetch(`/api/clips?upload_id=${encodeURIComponent(uploadId)}`)
      .then(async (res) => {
        if (cancelled) return;
        if (res.status === 404) {
          setClips([]);
          setLoading(false);
          return;
        }
        if (!res.ok) {
          setError("Could not load clips for this video. Refresh to try again.");
          setLoading(false);
          return;
        }
        const parsed = parseMagicClipsList(await res.json().catch(() => null));
        if (!parsed) {
          setError("The clips API returned an invalid response.");
        } else {
          setClips(parsed.clips);
        }
        setLoading(false);
      })
      .catch(() => {
        if (!cancelled) {
          setError("Could not reach the clips service.");
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [uploadId]);

  if (loading) {
    if (!showEmpty) return null;
    return (
      <section aria-labelledby="job-clips-heading" className={`${card} p-5 sm:p-6`}>
        <h2 id="job-clips-heading" className="text-lg font-semibold">
          Clips from this video
        </h2>
        <div className="mt-4 space-y-2" aria-label="Loading clips">
          <Skeleton className="h-20 w-full" />
          <Skeleton className="h-20 w-full" />
        </div>
      </section>
    );
  }

  if (error) {
    return (
      <section aria-labelledby="job-clips-heading" className={`${card} p-5 sm:p-6`} data-testid="job-clips-section">
        <h2 id="job-clips-heading" className="text-lg font-semibold">
          Clips from this video
        </h2>
        <div className="mt-3">
          <Notice title="Clips unavailable">{error}</Notice>
        </div>
      </section>
    );
  }

  if (!clips || clips.length === 0) {
    if (!showEmpty) return null;
    return (
      <section aria-labelledby="job-clips-heading" className={`${card} p-5 sm:p-6`} data-testid="job-clips-section">
        <h2 id="job-clips-heading" className="text-lg font-semibold">
          Clips from this video
        </h2>
        <p className="mt-2 text-sm text-muted">No scored clips have been generated for this upload yet.</p>
      </section>
    );
  }

  return (
    <section aria-labelledby="job-clips-heading" className={`${card} p-5 sm:p-6`} data-testid="job-clips-section">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h2 id="job-clips-heading" className="text-lg font-semibold">
            Clips from this video
          </h2>
          <p className="mt-0.5 text-sm text-muted">Sorted by highest clip score first.</p>
        </div>
        <Link
          href={`/clips?upload_id=${encodeURIComponent(uploadId)}`}
          className="text-sm text-muted underline underline-offset-4 hover:text-ink"
        >
          Open clips view
        </Link>
      </div>
      <ul className="mt-4 space-y-3" aria-label="Clips sorted by score" data-testid="clips-list">
        {clips.map((clip, i) => (
          <ClipRow key={clip.job_id} clip={clip} rank={i + 1} highlighted={clip.job_id === currentJobId} />
        ))}
      </ul>
    </section>
  );
}
