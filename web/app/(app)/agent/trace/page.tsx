import Link from "next/link";
import type { RunTrace, TraceEvent } from "@/lib/agent";
import { formatUsd } from "@/lib/agent";
import { api, isJobId } from "@/lib/api";
import { Notice, PageHeader, button, card } from "../../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Agent trace" };

function clock(value: string): string {
  return new Date(value).toISOString().slice(11, 19);
}

function ModelCall({ event }: { event: TraceEvent }) {
  return (
    <li className="py-3" data-testid="trace-model-call">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <p className="text-sm text-ink">
          Model call <span className="text-muted">({event.state})</span>
        </p>
        <p className="font-mono text-sm text-ink">
          {formatUsd(event.charged_usd ?? 0)}
          {event.estimated ? " estimated" : ""}
        </p>
      </div>
      <p className="text-xs text-muted">
        {clock(event.at)} UTC · {event.model} · {event.input_tokens ?? 0} in, {event.output_tokens ?? 0} out,{" "}
        {event.cache_read_tokens ?? 0} cache read · reserved {formatUsd(event.reserved_usd ?? 0)}
        {event.note ? ` · ${event.note}` : ""}
      </p>
    </li>
  );
}

function ToolCall({ event }: { event: TraceEvent }) {
  return (
    <li className="py-3" data-testid="trace-tool-call">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <p className="text-sm text-ink">
          <span className="font-mono">{event.tool}</span>{" "}
          <span className="text-muted">
            ({event.outcome}
            {event.status_code ? ` ${event.status_code}` : ""})
          </span>
        </p>
        {event.job_id ? (
          <Link href={`/jobs/${event.job_id}`} className="text-sm text-accent hover:underline">
            Job: {event.job_status}
            {event.provider_usd === null ? "" : `, ${formatUsd(event.provider_usd)} recorded`}
          </Link>
        ) : null}
      </div>
      <p className="text-xs text-muted">
        {clock(event.at)} UTC · arguments: {JSON.stringify(event.arguments ?? {})}
      </p>
      {event.result ? (
        <details className="mt-1 text-xs text-muted">
          <summary className="cursor-pointer">Result</summary>
          <pre className="mt-1 whitespace-pre-wrap break-words rounded-lg bg-sunken p-2 font-mono">{event.result}</pre>
        </details>
      ) : null}
    </li>
  );
}

export default async function AgentTracePage({ searchParams }: { searchParams: Promise<{ c?: string }> }) {
  const { c } = await searchParams;
  const asked = typeof c === "string" && isJobId(c) ? c : null;
  let trace: RunTrace[] | null = null;
  let failed = false;
  if (asked) {
    try {
      const res = await api(`/v1/agent/conversations/${asked}/trace`);
      if (res.ok) trace = (await res.json()) as RunTrace[];
      else failed = res.status !== 404;
    } catch {
      failed = true;
    }
  }
  return (
    <div className="space-y-6">
      <PageHeader
        title="Agent trace"
        description="Each model call and tool call of this conversation, with its result and cost. Newest message first."
        actions={
          <Link href={asked ? `/agent?c=${asked}` : "/agent"} className={button.secondary}>
            Back to the conversation
          </Link>
        }
      />
      {failed ? <Notice title="Could not load the trace">The server did not answer. Try again in a moment.</Notice> : null}
      {!failed && !trace ? <Notice title="Conversation not found">It does not exist on this account.</Notice> : null}
      {trace && trace.length === 0 ? <p className="text-sm text-muted">No messages yet.</p> : null}
      {trace?.map(({ run, events }) => (
        <section key={run.id} className={`${card} p-5`} data-testid="trace-run">
          <div className="flex flex-wrap items-baseline justify-between gap-3">
            <h2 className="font-semibold text-ink">
              {new Date(run.started_at).toISOString().slice(0, 16).replace("T", " ")} UTC · {run.status}
              {run.stop_reason ? ` (${run.stop_reason})` : ""}
            </h2>
            <p className="font-mono text-sm text-ink" data-testid="trace-run-cost">
              {formatUsd(run.claude_usd)}
              {run.claude_unsettled_usd > 0 ? ` + ${formatUsd(run.claude_unsettled_usd)} estimated` : ""}
            </p>
          </div>
          <ol className="mt-2 divide-y divide-line">
            {events.map((event, i) =>
              event.kind === "model_call" ? <ModelCall key={i} event={event} /> : <ToolCall key={i} event={event} />,
            )}
          </ol>
        </section>
      ))}
    </div>
  );
}
