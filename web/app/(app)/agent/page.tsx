import Link from "next/link";
import type { AgentAction, AgentAlert, AgentNote, AgentOutcome, AgentRun, AgentStatus, AgentTool, Conversation, ConversationDetail } from "@/lib/agent";
import { api, isJobId } from "@/lib/api";
import { formatUsd } from "@/lib/agent";
import { AgentAlerts } from "../../components/AgentAlerts";
import { AgentChat } from "../../components/AgentChat";
import { AgentMemory } from "../../components/AgentMemory";
import { Notice, PageHeader, button, card } from "../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Agent" };

async function read<T>(path: string): Promise<T | null> {
  try {
    const res = await api(path);
    return res.ok ? ((await res.json()) as T) : null;
  } catch {
    return null;
  }
}

export default async function AgentPage({ searchParams }: { searchParams: Promise<{ c?: string }> }) {
  const { c } = await searchParams;
  const asked = typeof c === "string" && isJobId(c) ? c : null;
  const [status, conversations, tools, alerts, notes] = await Promise.all([
    read<AgentStatus>("/v1/agent/status"),
    read<Conversation[]>("/v1/agent/conversations"),
    read<AgentTool[]>("/v1/agent/tools"),
    read<AgentAlert[]>("/v1/agent/alerts?unread=true"),
    read<AgentNote[]>("/v1/agent/memory"),
  ]);
  if (!status || !conversations || !tools) {
    return (
      <div className="space-y-6">
        <PageHeader title="Agent" />
        <Notice title="Could not load the agent">The server did not answer. Try again in a moment.</Notice>
      </div>
    );
  }
  const [detail, runs, actions, outcomes] = asked
    ? await Promise.all([
        read<ConversationDetail>(`/v1/agent/conversations/${asked}`),
        read<AgentRun[]>(`/v1/agent/conversations/${asked}/runs`),
        read<AgentAction[]>(`/v1/agent/conversations/${asked}/actions`),
        read<AgentOutcome[]>(`/v1/agent/conversations/${asked}/outcomes`),
      ])
    : [null, null, null, null];

  return (
    <div className="dark space-y-4 rounded-2xl border border-line bg-canvas p-3 text-ink sm:p-5 [--vs-accent:#c5adff] [--vs-on-accent:#20132e]">
      <PageHeader
        title="Agent"
        actions={
          <div className="flex flex-wrap items-center gap-3">
            <p className="text-sm text-muted" data-testid="agent-month-spend">
              Agent spend this month: <span className="font-mono text-ink">{formatUsd(status.tenant_month_usd)}</span>
            </p>
            {detail ? (
              <Link href={`/agent/trace?c=${detail.id}`} className={button.secondary}>
                Trace
              </Link>
            ) : null}
            <Link href="/agent/schedules" className={button.secondary}>
              Schedules
            </Link>
            <Link href="/agent/costs" className={button.secondary}>
              Costs
            </Link>
          </div>
        }
      />
      {status.available ? null : (
        <Notice tone="info" title="The agent is off" icon="info">
          {status.reason ?? "The operator has not turned it on."} You can still read earlier conversations.
        </Notice>
      )}
      <AgentAlerts initial={alerts ?? []} />
      {asked && !detail ? <Notice title="Conversation not found">It does not exist on this account.</Notice> : null}

      <div className="grid grid-cols-1 gap-3 xl:grid-cols-[13rem_minmax(0,1fr)]">
        <nav aria-label="Conversations" className={`${card} min-w-0 self-start p-2`}>
          <Link href="/agent" className={`${button.secondary} mb-2 w-full`}>
            New conversation
          </Link>
          {conversations.length === 0 ? (
            <p className="px-2 py-3 text-sm text-muted">No conversations yet.</p>
          ) : (
            <ul className="max-h-[28rem] space-y-0.5 overflow-y-auto">
              {conversations.map((row) => (
                <li key={row.id}>
                  <Link
                    href={`/agent?c=${row.id}`}
                    aria-current={row.id === asked ? "page" : undefined}
                    className={`block truncate rounded-lg px-3 py-2 text-sm hover:bg-sunken ${
                      row.id === asked ? "bg-sunken font-semibold text-ink" : "text-muted"
                    }`}
                  >
                    {row.title || "Untitled"}
                  </Link>
                </li>
              ))}
            </ul>
          )}
        </nav>
        {/* The key resets the composer and any error when another conversation opens. */}
        <AgentChat
          key={detail?.id ?? "new"}
          available={status.available}
          grantable={tools.filter((tool) => tool.needs_grant)}
          allTools={tools}
          initial={detail}
          initialRuns={runs ?? []}
          initialActions={actions ?? []}
          initialOutcomes={outcomes ?? []}
        />
      </div>
      {notes ? <AgentMemory initial={notes} /> : <Notice title="Could not load the notes">Try again in a moment.</Notice>}
    </div>
  );
}
