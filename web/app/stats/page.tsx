import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

type Analytics = {
  jobs_total: number;
  success_rate: number | null;
  rendered_seconds: number;
  median_turnaround_s: number | null;
  p95_turnaround_s: number | null;
  daily: { date: string; created: number }[];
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

function formatSeconds(s: number | null): string {
  if (s === null) return "—";
  if (s < 90) return `${s.toFixed(0)}s`;
  const m = s / 60;
  if (m < 90) return `${m.toFixed(1)}m`;
  return `${(m / 60).toFixed(1)}h`;
}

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

export default async function StatsPage() {
  // api() rejects when the backend is unreachable; treat that like an error status, not a page crash.
  const [analyticsRes, recs] = await Promise.all([
    api("/v1/analytics?days=30").catch(() => null),
    fetchRecommendations(),
  ]);

  if (!analyticsRes || !analyticsRes.ok) {
    return (
      <section className="space-y-4">
        <h1 className="text-xl font-semibold">Stats (last 30 days)</h1>
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          Could not reach the analytics API. Please try again later.
        </p>
      </section>
    );
  }

  let data: Analytics;
  try {
    data = (await analyticsRes.json()) as Analytics;
  } catch {
    return (
      <section className="space-y-4">
        <h1 className="text-xl font-semibold">Stats (last 30 days)</h1>
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          The analytics API returned an invalid response.
        </p>
      </section>
    );
  }

  const maxCreated = Math.max(1, ...data.daily.map((d) => d.created));

  const templates = Object.entries(data.by_template ?? {}).sort(([, a], [, b]) => b.jobs - a.jobs);

  const kpis: { label: string; value: string }[] = [
    { label: "Jobs", value: data.jobs_total.toLocaleString() },
    { label: "Success rate", value: data.success_rate === null ? "—" : `${Math.round(data.success_rate * 100)}%` },
    { label: "Rendered", value: formatSeconds(data.rendered_seconds) },
    { label: "Median turnaround", value: formatSeconds(data.median_turnaround_s) },
    { label: "p95 turnaround", value: formatSeconds(data.p95_turnaround_s) },
  ];

  const recRows =
    recs && recs.confidence !== "none"
      ? Object.entries(recs.scores)
          .filter(([, s]) => s.wins > 0 || s.tried > 0)
          .sort(([, a], [, b]) => b.win_weight - a.win_weight)
      : [];

  return (
    <section className="space-y-6">
      <h1 className="text-xl font-semibold">Stats (last 30 days)</h1>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
        {kpis.map(({ label, value }) => (
          <div
            key={label}
            className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-800/50"
          >
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">{label}</p>
            <p className="mt-1 text-xl font-semibold">{value}</p>
          </div>
        ))}
      </div>

      {recs ? (
        <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-800/50">
          <h2 className="text-sm font-medium">Recommended template</h2>
          <p className="mt-2 text-xl font-semibold">{recs.template}</p>
          <p className="mt-1 text-sm text-slate-500">
            Confidence: <span className="font-medium capitalize text-slate-700 dark:text-slate-300">{recs.confidence}</span>
          </p>
          {recs.reason ? <p className="mt-2 text-sm text-slate-600 dark:text-slate-400">{recs.reason}</p> : null}
          {recRows.length > 0 ? (
            <table className="mt-3 w-full text-left text-sm">
              <caption className="sr-only">Per-template A/B recommendation scores</caption>
              <thead>
                <tr className="text-xs uppercase tracking-wide text-slate-500">
                  <th scope="col" className="py-2">Template</th>
                  <th scope="col" className="py-2">Wins</th>
                  <th scope="col" className="py-2">Lost</th>
                  <th scope="col" className="py-2">Pooled view rate</th>
                </tr>
              </thead>
              <tbody>
                {recRows.map(([name, s]) => (
                  <tr key={name} className="border-t border-slate-200 dark:border-slate-700">
                    <td className="py-2">{name}</td>
                    <td className="py-2">{s.wins.toLocaleString()}</td>
                    <td className="py-2">{s.tried.toLocaleString()}</td>
                    <td className="py-2">{s.pooled_view_rate === null ? "—" : `${(s.pooled_view_rate * 100).toFixed(1)}%`}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : null}
        </div>
      ) : null}

      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-800/50">
        <h2 className="text-sm font-medium">Jobs created per day</h2>
        <div className="mt-4 flex h-40 items-end gap-1">
          {data.daily.map((d) => (
            <div key={d.date} className="flex h-full flex-1 items-end" title={`${d.date}: ${d.created}`}>
              <div
                role="img"
                aria-label={`${d.date}: ${d.created} jobs created`}
                className="w-full rounded-t bg-sky-600"
                style={{ height: `${Math.round((d.created / maxCreated) * 100)}%`, minHeight: d.created > 0 ? "2px" : "0" }}
              />
            </div>
          ))}
        </div>
        <p className="mt-2 text-xs text-slate-500">Peak: {maxCreated} jobs in one day</p>
      </div>

      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-800/50">
        <h2 className="text-sm font-medium">By template</h2>
        <table className="mt-3 w-full text-left text-sm">
          <thead>
            <tr className="text-xs uppercase tracking-wide text-slate-500">
              <th scope="col" className="py-2">Template</th>
              <th scope="col" className="py-2">Jobs</th>
              <th scope="col" className="py-2">Success rate</th>
            </tr>
          </thead>
          <tbody>
            {templates.map(([name, t]) => (
              <tr key={name} className="border-t border-slate-200 dark:border-slate-700">
                <td className="py-2">{name}</td>
                <td className="py-2">{t.jobs.toLocaleString()}</td>
                <td className="py-2">{t.jobs ? Math.round((t.succeeded / t.jobs) * 100) : 0}%</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
