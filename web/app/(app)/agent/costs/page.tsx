import Link from "next/link";
import type { AgentCosts } from "@/lib/agent";
import { formatUsd, shiftMonth } from "@/lib/agent";
import { api } from "@/lib/api";
import { Notice, PageHeader, button, card } from "../../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Agent costs" };

function Row({ label, value, hint, id }: { label: string; value: string; hint?: string; id?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-6 border-t border-line py-2.5 first:border-t-0">
      <div className="min-w-0">
        <dt className="text-sm text-ink">{label}</dt>
        {hint ? <p className="text-xs text-muted">{hint}</p> : null}
      </div>
      <dd className="font-mono text-sm text-ink" data-testid={id}>
        {value}
      </dd>
    </div>
  );
}

export default async function AgentCostsPage({ searchParams }: { searchParams: Promise<{ month?: string }> }) {
  const { month } = await searchParams;
  const asked = typeof month === "string" && /^\d{4}-(0[1-9]|1[0-2])$/.test(month) ? month : null;
  let costs: AgentCosts | null = null;
  try {
    const res = await api(`/v1/agent/costs${asked ? `?month=${asked}` : ""}`);
    costs = res.ok ? ((await res.json()) as AgentCosts) : null;
  } catch {
    costs = null;
  }
  if (!costs) {
    return (
      <div className="space-y-6">
        <PageHeader title="Agent costs" />
        <Notice title="Could not load the costs">The server did not answer. Try again in a moment.</Notice>
      </div>
    );
  }
  const { claude, provider } = costs;
  const thisMonth = new Date().toISOString().slice(0, 7);
  return (
    <div className="space-y-6">
      <PageHeader
        title="Agent costs"
        description={`${costs.month}, UTC. Claude and video provider money are separate limits, so they are not added together.`}
        actions={
          <div className="flex flex-wrap gap-2">
            <Link href={`/agent/costs?month=${shiftMonth(costs.month, -1)}`} className={button.secondary}>
              Earlier month
            </Link>
            {costs.month < thisMonth ? (
              <Link href={`/agent/costs?month=${shiftMonth(costs.month, 1)}`} className={button.secondary}>
                Later month
              </Link>
            ) : null}
            <Link href="/agent" className={button.secondary}>
              Back to the agent
            </Link>
          </div>
        }
      />
      {claude.estimated_calls > 0 ? (
        <Notice tone="info" title="Some charges are estimates" icon="info">
          {claude.estimated_calls} model {claude.estimated_calls === 1 ? "call has" : "calls have"} no known charge yet,
          so {claude.estimated_calls === 1 ? "it counts" : "they count"} at the most {claude.estimated_calls === 1 ? "it" : "they"} could cost.
        </Notice>
      ) : null}
      <div className="grid gap-6 lg:grid-cols-2">
        <section className={`${card} p-5`} aria-labelledby="costs-claude">
          <h2 id="costs-claude" className="font-semibold text-ink">
            Claude
          </h2>
          <p className="mb-2 text-xs text-muted">
            {costs.model}, prices {costs.price_version}
          </p>
          <dl>
            <Row
              id="costs-charged"
              label="Counts against the budget"
              value={formatUsd(claude.charged_usd)}
              hint={costs.tenant_cap_usd === null ? undefined : `This account's limit: ${formatUsd(costs.tenant_cap_usd)}`}
            />
            <Row id="costs-reconciled" label="Reconciled" hint="From the usage the provider reported" value={formatUsd(claude.reconciled_usd)} />
            <Row id="costs-estimated" label="Estimated" hint="Charge not known yet" value={formatUsd(claude.estimated_usd)} />
            <Row label="Reserved for reconciled calls" hint="The most those calls could have cost" value={formatUsd(claude.reserved_for_reconciled_usd)} />
            <Row
              id="costs-calls"
              label="Model calls"
              hint={`${claude.reconciled_calls} reconciled, ${claude.estimated_calls} estimated, ${claude.refused_calls} refused and free`}
              value={String(claude.model_calls)}
            />
            <Row
              label="Tokens"
              hint={`${claude.cache_write_tokens.toLocaleString("en-US")} cache write, ${claude.cache_read_tokens.toLocaleString("en-US")} cache read`}
              value={`${claude.input_tokens.toLocaleString("en-US")} in, ${claude.output_tokens.toLocaleString("en-US")} out`}
            />
          </dl>
        </section>
        <section className={`${card} p-5`} aria-labelledby="costs-provider">
          <h2 id="costs-provider" className="font-semibold text-ink">
            Video providers
          </h2>
          <p className="mb-2 text-xs text-muted">Only what jobs recorded. This is not a bill.</p>
          <dl>
            <Row id="costs-provider-recorded" label="Recorded, all jobs" value={formatUsd(provider.recorded_usd)} />
            <Row id="costs-provider-agent" label="Recorded, jobs from the agent" value={formatUsd(provider.agent_recorded_usd)} hint={`${provider.agent_jobs} jobs from the agent`} />
            <Row id="costs-jobs" label="Jobs with a record" value={`${provider.jobs_with_a_record} of ${provider.jobs}`} />
          </dl>
          <h3 className="mt-4 text-sm font-medium text-ink">Not counted</h3>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-xs text-muted">
            {provider.not_recorded.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}
