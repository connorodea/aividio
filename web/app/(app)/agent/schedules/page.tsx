import Link from "next/link";
import type { AgentSchedule, AgentStatus, AgentTool } from "@/lib/agent";
import { NOT_FOR_SCHEDULES } from "@/lib/agent";
import { api } from "@/lib/api";
import { AgentSchedules } from "../../../components/AgentSchedules";
import { Notice, PageHeader, button } from "../../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Agent schedules" };

async function read<T>(path: string): Promise<T | null> {
  try {
    const res = await api(path);
    return res.ok ? ((await res.json()) as T) : null;
  } catch {
    return null;
  }
}

export default async function AgentSchedulesPage() {
  const [status, schedules, tools] = await Promise.all([
    read<AgentStatus>("/v1/agent/status"),
    read<AgentSchedule[]>("/v1/agent/schedules?limit=100"),
    read<AgentTool[]>("/v1/agent/tools"),
  ]);
  const back = (
    <Link href="/agent" className={button.secondary}>
      Back to the agent
    </Link>
  );
  if (!status || !schedules || !tools) {
    return (
      <div className="space-y-6">
        <PageHeader title="Agent schedules" actions={back} />
        <Notice title="Could not load the schedules">The server did not answer. Try again in a moment.</Notice>
      </div>
    );
  }
  return (
    <div className="space-y-6">
      <PageHeader
        title="Agent schedules"
        description="The agent runs a prompt at set times with nobody watching. Each run spends from the same budget."
        actions={back}
      />
      {status.available ? null : (
        <Notice tone="info" title="The agent is off" icon="info">
          {status.reason ?? "The operator has not turned it on."} You can still pause and cancel schedules and read what
          they did.
        </Notice>
      )}
      <AgentSchedules
        available={status.available}
        initial={schedules}
        grantable={tools.filter((tool) => tool.needs_grant && !NOT_FOR_SCHEDULES.has(tool.name))}
      />
    </div>
  );
}
