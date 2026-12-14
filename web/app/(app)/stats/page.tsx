import Link from "next/link";
import {
  formatPercent,
  parsePostAnalytics,
  safeExternalHttpUrl,
  type PostAnalyticsSummary,
} from "@/lib/acceptance";
import { api } from "@/lib/api";
import { formatDuration } from "@/lib/format";
import { DailyBars, RateRing, TemplateBars } from "../../components/Charts";
import { Icon } from "../../components/Icon";
import { EmptyState, Notice, PageHeader, button, card } from "../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Stats" };

type Analytics = {
  jobs_total: number;
  by_status?: Record<string, number>;
  success_rate: number | null;
  rendered_seconds: number;
  median_turnaround_s: number | null;
  p95_turnaround_s: number | null;
  edits?: number;
  batch_jobs?: number;
  daily: { date: string; created: number; succeeded?: number; failed?: number }[];
  by_template: Record<string, { jobs: number; succeeded: number; rendered_seconds: number }>;
};

type Recommendations = {
  template: string;
  confidence: "none" | "low" | "medium" | "high";
  reason: string | null;
  scores: Record<
    string,
    {
      win_weight: number;
      wins: number;
      tried: number;
      impressions: number;
      views: number;
      experiments: number;
      pooled_view_rate: number | null;
    }
  >;
};

const WINDOWS = [7, 30, 90] as const;

const PLATFORM_LABELS: Record<string, string> = {
  youtube: "YouTube",
  tiktok: "TikTok",
  instagram: "Instagram",
};

async function fetchRecommendations(): Promise<Recommendations | null> {
  try {
    const res = await api("/v1/recommendations");
    if (!res.ok) return null;
    const data = (await res.json()) as Recommendations;
    if (
      typeof data?.template !== "string" ||
      !["none", "low", "medium", "high"].includes(data.confidence) ||
      typeof data.scores !== "object" ||
      data.scores === null
    ) {
      return null;
    }
    return data;
  } catch {
    return null;
  }
}

async function fetchPostAnalytics(
  days: number,
): Promise<{ data: PostAnalyticsSummary | null; error: string | null }> {
  try {
    const res = await api(`/v1/analytics/posts?days=${days}`);
    if (!res.ok) {
      return { data: null, error: `Could not load post analytics (status ${res.status}).` };
    }
    const parsed = parsePostAnalytics(await res.json().catch(() => null));
    if (!parsed) {
      return { data: null, error: "The post analytics API returned an invalid response." };
    }
    return { data: parsed, error: null };
  } catch {
    return { data: null, error: "Could not reach the post analytics API." };
  }
}

function WindowPicker({ days }: { days: number }) {
  return (
    <nav aria-label="Time window" className="flex rounded-full bg-surface p-1 ring-1 ring-line">
      {WINDOWS.map((d) => (
        <Link
          key={d}
          href={`/stats?days=${d}`}
          aria-current={d === days ? "page" : undefined}
          className={`rounded-full px-3.5 py-1.5 text-sm transition-colors ${
            d === days ? "bg-ink font-medium text-canvas" : "text-muted hover:text-ink"
          }`}
        >
          {d} days
        </Link>
      ))}
    </nav>
  );
}

function PostPerformanceSection({
  days,
  postStats,
  error,
}: {
  days: number;
  postStats: PostAnalyticsSummary | null;
  error: string | null;
}) {
  const activePlatforms = postStats
    ? Object.entries(postStats.by_platform).filter(([, m]) => m.views > 0 || m.likes > 0 || m.comments > 0 || m.shares > 0)
    : [];

  return (
    <section
      className={`${card} p-5 sm:p-6`}
      aria-labelledby="posts-heading"
      data-testid="post-analytics-section"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <div>
          <h2 id="posts-heading" className="font-semibold">
            Published post performance
          </h2>
          <p className="mt-0.5 text-sm text-muted">
            Per-post views, watch time, and engagement over the last {days} days.
          </p>
        </div>
        {activePlatforms.length > 0 ? (
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
            {activePlatforms.map(([platform, metrics]) => (
              <span
                key={platform}
                className="tabular inline-flex items-center gap-1.5 rounded-full bg-sunken px-2.5 py-1 ring-1 ring-line"
              >
                <span className="font-medium text-ink">{PLATFORM_LABELS[platform] ?? platform}</span>
                <span>{metrics.views.toLocaleString()} views</span>
              </span>
            ))}
          </div>
        ) : null}
      </div>

      {error ? (
        <div className="mt-4">
          <Notice tone="warn" title="Post analytics are unavailable right now">
            {error}
          </Notice>
        </div>
      ) : !postStats || postStats.posts.length === 0 ? (
        <p className="mt-4 text-sm text-muted" data-testid="post-analytics-empty">
          No published posts tracked in this window yet. Sync analytics after publishing to YouTube, TikTok, or
          Instagram to see per-post views and engagement.
        </p>
      ) : (
        <>
          <dl className="mt-5 grid grid-cols-2 gap-3 sm:grid-cols-4">
            {[
              { label: "Total views", value: postStats.totals.views.toLocaleString() },
              { label: "Watch time", value: formatDuration(postStats.totals.watch_seconds) },
              {
                label: "Engagements",
                value: (
                  postStats.totals.likes +
                  postStats.totals.comments +
                  postStats.totals.shares
                ).toLocaleString(),
                note: `${postStats.totals.likes.toLocaleString()} likes · ${postStats.totals.comments.toLocaleString()} comments · ${postStats.totals.shares.toLocaleString()} shares`,
              },
              {
                label: "Engagement rate",
                value: formatPercent(postStats.totals.engagement_rate),
                note:
                  postStats.totals.ctr !== null ? `CTR ${formatPercent(postStats.totals.ctr)}` : undefined,
              },
            ].map((item) => (
              <div key={item.label} className="rounded-xl bg-sunken p-3.5 ring-1 ring-line">
                <dt className="text-xs text-muted">{item.label}</dt>
                <dd className="tabular mt-1 font-display text-xl font-semibold leading-none">{item.value}</dd>
                {item.note ? <p className="mt-1.5 text-xs text-faint">{item.note}</p> : null}
              </div>
            ))}
          </dl>

          <div className="mt-6 overflow-x-auto">
            <table className="w-full min-w-[600px] text-left text-sm" data-testid="post-analytics-table">
              <caption className="sr-only">Per-post views, watch time, and engagement</caption>
              <thead>
                <tr className="text-xs text-muted">
                  <th scope="col" className="pb-2 pr-3 font-medium">Post</th>
                  <th scope="col" className="pb-2 pr-3 font-medium">Platform</th>
                  <th scope="col" className="pb-2 px-3 text-right font-medium">Views</th>
                  <th scope="col" className="pb-2 px-3 text-right font-medium">Watch time</th>
                  <th scope="col" className="pb-2 px-3 text-right font-medium">Likes / Comments / Shares</th>
                  <th scope="col" className="pb-2 pl-3 text-right font-medium">Engagement</th>
                </tr>
              </thead>
              <tbody className="tabular">
                {postStats.posts.map((post) => {
                  const externalUrl = safeExternalHttpUrl(post.post_url);
                  const displayTitle = post.title || post.external_post_id || post.publication_id.slice(0, 8);
                  return (
                    <tr key={post.publication_id} className="border-t border-line" data-testid="post-analytics-row">
                      <td className="py-2.5 pr-3">
                        <div className="flex flex-wrap items-center gap-2">
                          {post.job_id ? (
                            <Link
                              href={`/jobs/${post.job_id}`}
                              className="font-medium text-ink hover:underline underline-offset-4"
                            >
                              {displayTitle}
                            </Link>
                          ) : (
                            <span className="font-medium text-ink">{displayTitle}</span>
                          )}
                          {post.variant_key ? (
                            <span className="rounded bg-sunken px-1.5 py-0.5 text-[11px] font-medium text-muted ring-1 ring-line">
                              Variant {post.variant_key}
                            </span>
                          ) : null}
                          {externalUrl ? (
                            <a
                              href={externalUrl}
                              target="_blank"
                              rel="noreferrer"
                              aria-label={`Open ${displayTitle} on ${PLATFORM_LABELS[post.platform] ?? post.platform}`}
                              className="inline-flex text-muted hover:text-ink"
                            >
                              <Icon name="external" className="size-3.5" />
                            </a>
                          ) : null}
                        </div>
                        {post.last_sync_error ? (
                          <p className="mt-0.5 text-xs text-danger">Sync issue: {post.last_sync_error}</p>
                        ) : null}
                      </td>
                      <td className="py-2.5 pr-3">
                        <span className="capitalize">{PLATFORM_LABELS[post.platform] ?? post.platform}</span>
                        {post.state ? <span className="ml-1.5 text-xs text-faint">({post.state})</span> : null}
                      </td>
                      <td className="py-2.5 px-3 text-right font-medium">{post.views.toLocaleString()}</td>
                      <td className="py-2.5 px-3 text-right">{formatDuration(post.watch_seconds)}</td>
                      <td className="py-2.5 px-3 text-right text-muted">
                        {post.likes.toLocaleString()} / {post.comments.toLocaleString()} / {post.shares.toLocaleString()}
                      </td>
                      <td className="py-2.5 pl-3 text-right font-medium">
                        {formatPercent(post.engagement_rate)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}

export default async function StatsPage({ searchParams }: { searchParams: Promise<{ days?: string }> }) {
  const raw = Number((await searchParams).days ?? 30);
  const days = (WINDOWS as readonly number[]).includes(raw) ? raw : 30;

  // api() rejects when the backend is unreachable; treat that like an error status, not a page crash.
  const [analyticsRes, recs, postResult] = await Promise.all([
    api(`/v1/analytics?days=${days}`).catch(() => null),
    fetchRecommendations(),
    fetchPostAnalytics(days),
  ]);

  const header = (
    <PageHeader
      title="Stats"
      description={`How your videos performed over the last ${days} days.`}
      actions={<WindowPicker days={days} />}
    />
  );

  let data: Analytics | null = null;
  if (analyticsRes?.ok) {
    try {
      data = (await analyticsRes.json()) as Analytics;
    } catch {
      data = null;
    }
  }

  if (!data) {
    return (
      <div className="space-y-8">
        {header}
        <Notice title="Stats are unavailable right now">
          {analyticsRes
            ? "The analytics API returned an invalid response. Please try again later."
            : "Could not reach the analytics API. Please try again later."}
        </Notice>
        <PostPerformanceSection days={days} postStats={postResult.data} error={postResult.error} />
      </div>
    );
  }

  if (data.jobs_total === 0) {
    return (
      <div className="space-y-8">
        {header}
        <EmptyState
          icon="stats"
          title="No videos in this window"
          action={
            <Link href="/" className={button.primary}>
              Create a video
            </Link>
          }
        >
          Stats appear after your first video. Try a longer window, or make one now.
        </EmptyState>
        <PostPerformanceSection days={days} postStats={postResult.data} error={postResult.error} />
      </div>
    );
  }

  const templates = Object.entries(data.by_template ?? {})
    .map(([name, t]) => ({ name, ...t }))
    .sort((a, b) => b.jobs - a.jobs);
  const failed = data.by_status?.failed ?? 0;
  const ready = data.by_status?.succeeded ?? 0;

  const kpis: { label: string; value: string; note?: string }[] = [
    {
      label: "Videos made",
      value: data.jobs_total.toLocaleString(),
      note: data.edits ? `${data.edits} from edits or exports` : undefined,
    },
    { label: "Minutes rendered", value: (data.rendered_seconds / 60).toFixed(1), note: "Total length of finished videos" },
    { label: "Median turnaround", value: formatDuration(data.median_turnaround_s), note: "From queue to ready" },
    { label: "Slowest 5%", value: formatDuration(data.p95_turnaround_s), note: "p95 turnaround" },
  ];

  const recRows =
    recs && recs.confidence !== "none"
      ? Object.entries(recs.scores)
          .filter(([, s]) => s.wins > 0 || s.tried > 0)
          .sort(([, a], [, b]) => b.win_weight - a.win_weight)
      : [];

  return (
    <div className="space-y-8">
      {header}

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {kpis.map(({ label, value, note }) => (
          <div key={label} className={`${card} p-5`}>
            <p className="text-sm text-muted">{label}</p>
            <p className="tabular mt-2 font-display text-[28px] font-semibold leading-none tracking-[-0.02em]">{value}</p>
            {note ? <p className="mt-2 text-xs text-faint">{note}</p> : null}
          </div>
        ))}
      </div>

      <PostPerformanceSection days={days} postStats={postResult.data} error={postResult.error} />

      <div className="grid gap-4 lg:grid-cols-3">
        <section className={`${card} p-5 sm:p-6 lg:col-span-2`} aria-labelledby="daily-heading">
          <div className="flex flex-wrap items-baseline justify-between gap-3">
            <h2 id="daily-heading" className="font-semibold">
              Videos per day
            </h2>
            <div className="flex items-center gap-4 text-xs text-muted">
              <span className="flex items-center gap-1.5">
                <span className="size-2.5 rounded-sm bg-ink" /> Ready
              </span>
              <span className="flex items-center gap-1.5">
                <span className="size-2.5 rounded-sm bg-danger" /> Failed
              </span>
              <span className="flex items-center gap-1.5">
                <span className="size-2.5 rounded-sm bg-line-strong" /> Other
              </span>
            </div>
          </div>
          <div className="mt-4">
            <DailyBars days={data.daily} />
          </div>
        </section>

        <section className={`${card} flex flex-col p-5 sm:p-6`} aria-labelledby="rate-heading">
          <h2 id="rate-heading" className="font-semibold">
            Success rate
          </h2>
          <div className="flex flex-1 flex-col items-center justify-center gap-3 py-4">
            <RateRing value={data.success_rate} label="Success rate" />
            <p className="tabular text-sm text-muted">
              {ready} ready · {failed} failed
            </p>
          </div>
        </section>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <section className={`${card} p-5 sm:p-6`} aria-labelledby="tpl-heading">
          <h2 id="tpl-heading" className="font-semibold">
            By template
          </h2>
          <div className="mt-5">
            <TemplateBars rows={templates} />
          </div>
          <table className="mt-6 w-full text-left text-sm">
            <caption className="sr-only">Videos and success rate per template</caption>
            <thead>
              <tr className="text-xs text-muted">
                <th scope="col" className="pb-2 font-medium">Template</th>
                <th scope="col" className="pb-2 text-right font-medium">Videos</th>
                <th scope="col" className="pb-2 text-right font-medium">Success rate</th>
                <th scope="col" className="pb-2 text-right font-medium">Rendered</th>
              </tr>
            </thead>
            <tbody className="tabular">
              {templates.map((t) => (
                <tr key={t.name} className="border-t border-line">
                  <td className="py-2.5 capitalize">{t.name}</td>
                  <td className="py-2.5 text-right">{t.jobs.toLocaleString()}</td>
                  <td className="py-2.5 text-right">{t.jobs ? Math.round((t.succeeded / t.jobs) * 100) : 0}%</td>
                  <td className="py-2.5 text-right">{formatDuration(t.rendered_seconds)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>

        {recs ? (
          <section className={`${card} p-5 sm:p-6`} aria-labelledby="rec-heading">
            <div className="flex items-start justify-between gap-3">
              <h2 id="rec-heading" className="font-semibold">
                Recommended template
              </h2>
              <span className="inline-flex items-center gap-1 rounded-full bg-sunken px-2.5 py-0.5 text-xs capitalize text-muted">
                Confidence: {recs.confidence}
              </span>
            </div>
            <div className="mt-4 flex items-center gap-3">
              <span className="grid size-11 place-items-center rounded-xl bg-accent text-on-accent">
                <Icon name="spark" className="size-5" />
              </span>
              <p className="font-display text-2xl font-semibold capitalize">{recs.template}</p>
            </div>
            <p className="mt-3 text-sm text-muted">
              {recs.reason ??
                (recs.confidence === "none"
                  ? "Run an A/B test to get a recommendation based on your own viewers."
                  : "Picked from your A/B test results. New videos start with this template.")}
            </p>
            {recRows.length > 0 ? (
              <table className="mt-5 w-full text-left text-sm">
                <caption className="sr-only">Per-template A/B recommendation scores</caption>
                <thead>
                  <tr className="text-xs text-muted">
                    <th scope="col" className="pb-2 font-medium">Template</th>
                    <th scope="col" className="pb-2 text-right font-medium">Wins</th>
                    <th scope="col" className="pb-2 text-right font-medium">Lost</th>
                    <th scope="col" className="pb-2 text-right font-medium">View rate</th>
                  </tr>
                </thead>
                <tbody className="tabular">
                  {recRows.map(([name, s]) => (
                    <tr key={name} className="border-t border-line">
                      <td className="py-2.5 capitalize">{name}</td>
                      <td className="py-2.5 text-right">{s.wins.toLocaleString()}</td>
                      <td className="py-2.5 text-right">{s.tried.toLocaleString()}</td>
                      <td className="py-2.5 text-right">
                        {s.pooled_view_rate === null ? "—" : `${(s.pooled_view_rate * 100).toFixed(1)}%`}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : null}
          </section>
        ) : null}
      </div>
    </div>
  );
}
