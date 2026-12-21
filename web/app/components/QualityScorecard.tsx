"use client";

import { useEffect, useState } from "react";
import {
  flattenScorecardChecks,
  parseQualityScorecard,
  type QualityScorecardData,
} from "@/lib/acceptance";
import { Icon } from "./Icon";
import { useToast } from "./Toast";
import { Notice, Skeleton, button, card } from "./ui";

function extractError(body: unknown, fallback: string): string {
  const b = body as { detail?: unknown; error?: unknown } | null;
  if (typeof b?.detail === "string" && b.detail.trim()) return b.detail;
  if (typeof b?.error === "string" && b.error.trim()) return b.error;
  return fallback;
}

const OUTCOME_STYLES = {
  pass: "bg-success-soft text-success ring-success/30",
  fail: "bg-danger-soft text-danger ring-danger/30",
  na: "bg-sunken text-muted ring-line-strong",
} as const;

const OUTCOME_LABEL = {
  pass: "Pass",
  fail: "Fail",
  na: "N/A",
} as const;

export function QualityScorecard({ jobId }: { jobId: string }) {
  const notify = useToast();
  const [scorecard, setScorecard] = useState<QualityScorecardData | null>(null);
  const [missing, setMissing] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [verdictBusy, setVerdictBusy] = useState(false);
  const [note, setNote] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);

  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`/api/jobs/${jobId}/scorecard`);
        if (cancelled) return;
        if (res.status === 404) {
          setScorecard(null);
          setMissing(true);
          setError(null);
          return;
        }
        if (!res.ok) {
          setError(`Could not load quality scorecard (error ${res.status}).`);
          return;
        }
        const parsed = parseQualityScorecard(await res.json().catch(() => null));
        if (cancelled) return;
        if (!parsed) {
          setError("The scorecard API returned an invalid response.");
          return;
        }
        setScorecard(parsed);
        setMissing(false);
        setError(null);
        setNote(parsed.human_verdict.note);
      } catch {
        if (!cancelled) setError("Could not reach the scorecard service.");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [jobId, reloadTick]);

  function retryLoad() {
    setLoading(true);
    setError(null);
    setMissing(false);
    setReloadTick((n) => n + 1);
  }

  async function runScorecard() {
    setRunning(true);
    setActionError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/scorecard`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        setActionError(extractError(body, `Could not run scorecard (error ${res.status}).`));
        return;
      }
      const parsed = parseQualityScorecard(body);
      if (!parsed) {
        setActionError("The scorecard API returned an invalid response.");
        return;
      }
      setScorecard(parsed);
      setMissing(false);
      setNote(parsed.human_verdict.note);
      notify("Quality scorecard updated.", "success");
    } catch {
      setActionError("Could not reach the scorecard service.");
    } finally {
      setRunning(false);
    }
  }

  async function submitVerdict(verdict: "accepted" | "rejected" | "pending") {
    setVerdictBusy(true);
    setActionError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/scorecard/verdict`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verdict, note }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        setActionError(extractError(body, `Could not save reviewer verdict (error ${res.status}).`));
        return;
      }
      const parsed = parseQualityScorecard(body);
      if (parsed) {
        setScorecard(parsed);
        setNote(parsed.human_verdict.note);
        notify(`Reviewer verdict saved: ${verdict}.`, "success");
      }
    } catch {
      setActionError("Could not reach the scorecard service.");
    } finally {
      setVerdictBusy(false);
    }
  }

  return (
    <section
      aria-labelledby="scorecard-heading"
      data-testid="quality-scorecard"
      className={`${card} space-y-4 p-5 sm:p-6`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id="scorecard-heading" className="text-lg font-semibold">
            Quality scorecard
          </h2>
          <p className="mt-0.5 text-sm text-muted">
            {scorecard?.reference?.profile_id
              ? `Measured against reference profile "${scorecard.reference.profile_id}".`
              : "Measured profile, director checks, and publish-gate status."}
          </p>
        </div>

        {scorecard ? (
          <span
            data-testid="scorecard-overall"
            className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-semibold ring-1 ring-inset ${
              scorecard.status === "pass"
                ? "bg-success-soft text-success ring-success/30"
                : "bg-warn-soft text-warn ring-warn/30"
            }`}
          >
            <Icon name={scorecard.status === "pass" ? "check" : "alert"} className="size-3.5" />
            {scorecard.status === "pass" ? "Pass" : "Needs review"}
          </span>
        ) : missing ? (
          <span
            data-testid="scorecard-overall"
            className="inline-flex items-center rounded-full bg-sunken px-3 py-1 text-xs font-semibold text-muted ring-1 ring-inset ring-line-strong"
          >
            Not scored
          </span>
        ) : null}
      </div>

      {loading ? (
        <div className="space-y-2" aria-label="Loading quality scorecard">
          <Skeleton className="h-12 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      ) : error ? (
        <div className="space-y-3">
          <Notice title="Quality scorecard unavailable">{error}</Notice>
          <button type="button" onClick={retryLoad} className={button.secondary}>
            <Icon name="refresh" className="size-4" />
            Retry
          </button>
        </div>
      ) : missing ? (
        <div className="space-y-4">
          <div data-testid="publish-gate">
            <Notice tone="warn" title="Publish gate: Blocked">
              No scorecard has been generated for this video yet. Run the scorecard before approving publication.
            </Notice>
          </div>
          {actionError ? (
            <p role="alert" className="text-sm text-danger">
              {actionError}
            </p>
          ) : null}
          <button type="button" onClick={runScorecard} disabled={running} className={button.secondary}>
            <Icon name="refresh" className="size-4" />
            {running ? "Scoring…" : "Run scorecard"}
          </button>
        </div>
      ) : scorecard ? (
        <>
          <div data-testid="publish-gate" data-gate-open={scorecard.publish_gate.open ? "true" : "false"}>
            {scorecard.publish_gate.open ? (
              <Notice tone="success" title="Publish gate: Open">
                This video passes the quality bar and has no reviewer rejection. Publication still requires explicit
                human approval.
              </Notice>
            ) : (
              <Notice tone="danger" title="Publish gate: Blocked">
                {scorecard.publish_gate.reason ?? "This video cannot be published until all quality checks pass."}
              </Notice>
            )}
          </div>

          <ul
            aria-label="Quality scorecard checks"
            data-testid="scorecard-checks"
            className="divide-y divide-line rounded-xl ring-1 ring-line"
          >
            {flattenScorecardChecks(scorecard).map((row) => (
              <li
                key={row.id}
                data-testid="scorecard-check-row"
                data-outcome={row.outcome}
                className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5 text-sm"
              >
                <div className="min-w-0">
                  <span className="font-medium text-ink">{row.label}</span>
                  <span className="ml-2 text-xs text-faint">{row.group}</span>
                </div>
                <div className="flex items-center gap-3">
                  <span className="tabular text-xs text-muted">{row.detail}</span>
                  <span
                    className={`inline-flex min-w-12 items-center justify-center rounded-full px-2 py-0.5 text-xs font-semibold ring-1 ring-inset ${OUTCOME_STYLES[row.outcome]}`}
                  >
                    {OUTCOME_LABEL[row.outcome]}
                  </span>
                </div>
              </li>
            ))}
          </ul>

          {scorecard.defects.length > 0 ? (
            <div className="rounded-xl bg-sunken px-4 py-3 text-sm ring-1 ring-line">
              <p className="font-semibold text-ink">Blocking findings</p>
              <ul className="mt-1.5 list-disc space-y-1 pl-5 text-xs text-muted">
                {scorecard.defects.map((defect, i) => (
                  <li key={i}>{defect}</li>
                ))}
              </ul>
            </div>
          ) : null}

          <div className="space-y-3 border-t border-line pt-4">
            <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
              <span className="font-medium text-ink">
                Reviewer verdict:{" "}
                <span className="capitalize" data-testid="scorecard-verdict">
                  {scorecard.human_verdict.verdict}
                </span>
              </span>
              <button type="button" onClick={runScorecard} disabled={running} className={button.ghost}>
                <Icon name="refresh" className="size-3.5" />
                {running ? "Re-scoring…" : "Re-run scorecard"}
              </button>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <label htmlFor={`verdict-note-${jobId}`} className="sr-only">
                Reviewer note
              </label>
              <input
                id={`verdict-note-${jobId}`}
                type="text"
                value={note}
                maxLength={500}
                onChange={(e) => setNote(e.target.value)}
                placeholder="Optional reviewer note"
                className="min-w-[12rem] flex-1 rounded-lg bg-surface px-3 py-2 text-sm text-ink ring-1 ring-line-strong placeholder:text-faint focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
              <button
                type="button"
                disabled={verdictBusy}
                onClick={() => submitVerdict("accepted")}
                className={button.secondary}
              >
                Accept
              </button>
              <button
                type="button"
                disabled={verdictBusy}
                onClick={() => submitVerdict("rejected")}
                className={button.danger}
              >
                Reject
              </button>
            </div>

            {actionError ? (
              <p role="alert" className="text-sm text-danger">
                {actionError}
              </p>
            ) : null}
          </div>
        </>
      ) : null}
    </section>
  );
}
