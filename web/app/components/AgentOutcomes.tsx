"use client";

import Link from "next/link";
import { useState } from "react";
import { briefWords, errorText, outcomeWords, type AgentOutcome } from "@/lib/agent";
import { Notice, button, card } from "./ui";

const TONE: Partial<Record<AgentOutcome["status"], string>> = {
  passed: "text-success",
  failed: "text-danger",
  unverifiable: "text-warn",
};

/** Each video the agent was told to check: what was measured, and what the server did about it. Text in a brief or a
 *  check can quote a document, so it is shown as plain text only. */
export function AgentOutcomes({
  conversationId,
  outcomes,
  onChange,
}: {
  conversationId: string;
  outcomes: AgentOutcome[];
  onChange: (row: AgentOutcome) => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);

  async function cancel(id: string) {
    setBusy(id);
    setProblem(null);
    try {
      const res = await fetch(`/api/agent/conversations/${conversationId}/outcomes/${id}/cancel`, { method: "POST" });
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error(errorText(body, `The server answered ${res.status}.`));
      onChange(body as AgentOutcome);
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The check was not stopped.");
    } finally {
      setBusy(null);
    }
  }

  if (outcomes.length === 0) return null;
  return (
    <section aria-labelledby="agent-outcomes" className={`${card} p-5`}>
      <h2 id="agent-outcomes" className="font-display text-lg font-semibold">
        Video checks
      </h2>
      <p className="mt-1 text-sm text-muted">
        These measure the file. They do not watch the picture or judge if the video is good.
      </p>
      {problem ? (
        <div className="mt-3">
          <Notice title="Could not stop this check">{problem}</Notice>
        </div>
      ) : null}
      <ul className="mt-3 divide-y divide-line">
        {outcomes.map((outcome) => (
          <li key={outcome.id} className="py-3 text-sm" data-testid="agent-outcome">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
              <span className={`font-medium ${TONE[outcome.status] ?? ""}`} data-testid="agent-outcome-status">
                {outcomeWords(outcome.status)}
              </span>
              <span className="text-muted">
                {outcome.revisions} of {outcome.max_revisions} revisions
              </span>
              {outcome.finished_at === null ? (
                <button
                  type="button"
                  disabled={busy === outcome.id}
                  className={`${button.secondary} ml-auto disabled:opacity-50`}
                  onClick={() => void cancel(outcome.id)}
                >
                  Stop checking
                </button>
              ) : null}
            </div>
            <p className="mt-1 break-words text-muted">{briefWords(outcome.brief)}</p>
            {outcome.reason ? <p className="mt-1 break-words">{outcome.reason}</p> : null}
            {outcome.passes.length > 0 ? (
              <ol className="mt-2 space-y-2">
                {outcome.passes.map((pass, index) => (
                  <li key={`${pass.job_id}-${pass.at}`} className="rounded-lg bg-sunken p-3" data-testid="agent-outcome-pass">
                    <div className="flex flex-wrap items-baseline gap-x-3">
                      <span className="font-medium">Video {index + 1}</span>
                      <span className="font-mono text-xs">{Math.round(pass.score * 100)}%</span>
                      <Link href={`/jobs/${pass.job_id}`} className="text-xs underline">
                        Open video
                      </Link>
                    </div>
                    {pass.checks.length === 0 ? <p className="mt-1 text-xs text-muted">The job did not finish, so there was no file to measure.</p> : null}
                    <ul className="mt-1 space-y-0.5 font-mono text-xs">
                      {pass.checks.map((check) => (
                        <li key={check.name} className={`break-words ${check.passed ? "text-muted" : "text-danger"}`}>
                          {check.passed ? "pass" : "FAIL"} {check.name}: {check.detail}
                        </li>
                      ))}
                    </ul>
                  </li>
                ))}
              </ol>
            ) : null}
          </li>
        ))}
      </ul>
    </section>
  );
}
