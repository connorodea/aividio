"use client";

import Link from "next/link";
import { useState, useSyncExternalStore, type FormEvent } from "react";
import {
  errorText,
  formatInZone,
  scheduleBody,
  scheduleTiming,
  type AgentSchedule,
  type AgentTool,
  type ScheduleForm,
  type ScheduleOccurrence,
} from "@/lib/agent";
import { Notice, button, card, input } from "./ui";

const never = () => () => {};
const browserZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

const STATUS_TONE: Record<AgentSchedule["status"], string> = {
  active: "bg-success-soft text-success",
  paused: "bg-warn-soft text-warn",
  cancelled: "bg-sunken text-muted",
  finished: "bg-sunken text-muted",
};

async function send<T>(path: string, body: unknown, fallback: string): Promise<T> {
  const res = await fetch(`/api/agent/${path}`, { method: "POST", body: JSON.stringify(body) });
  const answer = await res.json().catch(() => null);
  if (!res.ok) throw new Error(errorText(answer, fallback));
  return answer as T;
}

function Occurrences({ schedule }: { schedule: AgentSchedule }) {
  const [rows, setRows] = useState<ScheduleOccurrence[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setError(null);
    try {
      const res = await fetch(`/api/agent/schedules/${schedule.id}/occurrences`);
      const answer = await res.json().catch(() => null);
      if (!res.ok) throw new Error(errorText(answer, "Could not load the past runs."));
      setRows(answer as ScheduleOccurrence[]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load the past runs.");
    }
  }

  return (
    <details
      className="mt-3 text-sm"
      data-testid="schedule-occurrences"
      onToggle={(event) => {
        if (event.currentTarget.open) void load();
      }}
    >
      <summary className="cursor-pointer text-muted hover:text-ink">Past runs</summary>
      {error ? <p className="mt-2 text-danger">{error}</p> : null}
      {rows === null && !error ? <p className="mt-2 text-muted">Loading…</p> : null}
      {rows?.length === 0 ? <p className="mt-2 text-muted">No runs yet.</p> : null}
      {rows && rows.length > 0 ? (
        <ul className="mt-2 divide-y divide-line">
          {rows.map((row) => (
            <li key={row.id} className="flex flex-wrap items-baseline gap-x-3 gap-y-1 py-2" data-testid="schedule-occurrence">
              <span className="text-ink">{formatInZone(row.scheduled_for, schedule.time_zone)}</span>
              <span className="font-mono text-xs text-muted">{row.status}</span>
              {row.detail ? <span className="text-xs text-muted">{row.detail}</span> : null}
              {row.conversation_id ? (
                <Link href={`/agent?c=${row.conversation_id}`} className="text-xs underline">
                  Conversation
                </Link>
              ) : null}
              {row.conversation_id ? (
                <Link href={`/agent/trace?c=${row.conversation_id}`} className="text-xs underline">
                  Trace
                </Link>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
    </details>
  );
}

function ScheduleRow({
  schedule,
  available,
  onChange,
}: {
  schedule: AgentSchedule;
  available: boolean;
  onChange: (row: AgentSchedule) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const over = schedule.status === "cancelled" || schedule.status === "finished";

  async function act(action: "pause" | "resume" | "cancel") {
    setBusy(true);
    setError(null);
    try {
      onChange(await send<AgentSchedule>(`schedules/${schedule.id}/${action}`, {}, `Could not ${action} this schedule.`));
      setConfirming(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : `Could not ${action} this schedule.`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <li className={`${card} p-5`} data-testid="schedule-row">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="flex flex-wrap items-center gap-2 font-semibold text-ink">
            {schedule.name}
            <span className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${STATUS_TONE[schedule.status]}`} data-testid="schedule-status">
              {schedule.status}
            </span>
          </h3>
          <p className="mt-1 font-mono text-xs text-muted" data-testid="schedule-timing">
            {scheduleTiming(schedule)}
          </p>
        </div>
        {over ? null : (
          <div className="flex flex-wrap gap-2">
            {schedule.status === "active" ? (
              <button type="button" className={button.secondary} disabled={busy} onClick={() => act("pause")}>
                Pause
              </button>
            ) : (
              <button
                type="button"
                className={button.secondary}
                disabled={busy || !available}
                title={available ? undefined : "The agent is off"}
                onClick={() => act("resume")}
              >
                Resume
              </button>
            )}
            {confirming ? (
              <>
                <button type="button" className={button.danger} disabled={busy} onClick={() => act("cancel")}>
                  Yes, stop for good
                </button>
                <button type="button" className={button.ghost} disabled={busy} onClick={() => setConfirming(false)}>
                  Keep it
                </button>
              </>
            ) : (
              <button type="button" className={button.secondary} disabled={busy} onClick={() => setConfirming(true)}>
                Cancel schedule
              </button>
            )}
          </div>
        )}
      </div>
      <p className="mt-3 whitespace-pre-wrap text-sm text-ink">{schedule.prompt}</p>
      <dl className="mt-3 space-y-1 text-xs text-muted">
        {schedule.next_run_at && schedule.status === "active" ? (
          <div data-testid="schedule-next">
            <dt className="inline">Next run: </dt>
            <dd className="inline">{formatInZone(schedule.next_run_at, schedule.time_zone)}</dd>
          </div>
        ) : null}
        {schedule.pause_reason ? (
          <div data-testid="schedule-reason">
            <dt className="inline">Stopped because: </dt>
            <dd className="inline">{schedule.pause_reason}</dd>
          </div>
        ) : null}
        {schedule.granted_tools.length > 0 ? (
          <div>
            <dt className="inline">Allowed tools: </dt>
            <dd className="inline font-mono">{schedule.granted_tools.join(", ")}</dd>
          </div>
        ) : null}
        {schedule.max_usd_per_run !== null ? (
          <div>
            <dt className="inline">Limit per run: </dt>
            <dd className="inline font-mono">${schedule.max_usd_per_run}</dd>
          </div>
        ) : null}
      </dl>
      {error ? (
        <div className="mt-3">
          <Notice title="That did not work">{error}</Notice>
        </div>
      ) : null}
      <Occurrences schedule={schedule} />
    </li>
  );
}

function NewSchedule({
  available,
  grantable,
  onCreated,
}: {
  available: boolean;
  grantable: AgentTool[];
  onCreated: (row: AgentSchedule) => void;
}) {
  const detectedZone = useSyncExternalStore(never, browserZone, () => "");
  const [zone, setZone] = useState<string | null>(null);
  const [form, setForm] = useState<Omit<ScheduleForm, "timeZone">>({
    name: "",
    prompt: "",
    mode: "cron",
    cron: "",
    missedPolicy: "skip",
    delayMinutes: "",
    maxRuns: "",
    maxUsdPerRun: "",
    grantedTools: [],
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = (change: Partial<typeof form>) => setForm((current) => ({ ...current, ...change }));

  async function submit(event: FormEvent) {
    event.preventDefault();
    const built = scheduleBody({ ...form, timeZone: zone ?? detectedZone });
    if ("problem" in built) {
      setError(built.problem);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      onCreated(await send<AgentSchedule>("schedules", built.body, "Could not make this schedule."));
      setZone(null);
      setForm({ ...form, name: "", prompt: "", cron: "", delayMinutes: "", maxRuns: "", maxUsdPerRun: "", grantedTools: [] });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not make this schedule.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className={`${card} space-y-4 self-start p-5`} aria-labelledby="new-schedule">
      <h2 id="new-schedule" className="font-semibold text-ink">
        New schedule
      </h2>
      <label className="block space-y-1 text-sm">
        <span className="text-ink">Name</span>
        <input id="schedule-name" className={input} maxLength={200} value={form.name} onChange={(e) => set({ name: e.target.value })} />
      </label>
      <label className="block space-y-1 text-sm">
        <span className="text-ink">What the agent should do each time</span>
        <textarea className={`${input} resize-y`} rows={3} maxLength={8000} value={form.prompt} onChange={(e) => set({ prompt: e.target.value })} />
      </label>
      <fieldset className="space-y-1 text-sm">
        <legend className="text-ink">When</legend>
        <label className="mr-4 inline-flex items-center gap-2">
          <input type="radio" name="schedule-mode" checked={form.mode === "cron"} onChange={() => set({ mode: "cron" })} />
          At set times
        </label>
        <label className="inline-flex items-center gap-2">
          <input type="radio" name="schedule-mode" checked={form.mode === "continuous"} onChange={() => set({ mode: "continuous" })} />
          Again and again
        </label>
      </fieldset>
      {form.mode === "cron" ? (
        <>
          <label className="block space-y-1 text-sm">
            <span className="text-ink">Cron line</span>
            <input className={`${input} font-mono`} placeholder="0 9 * * 1" maxLength={100} value={form.cron} onChange={(e) => set({ cron: e.target.value })} />
            <span className="block text-xs text-muted">Minute, hour, day of month, month, day of week. 0 is Sunday.</span>
          </label>
          <label className="block space-y-1 text-sm">
            <span className="text-ink">Time zone</span>
            <input className={input} maxLength={64} value={zone ?? detectedZone} onChange={(e) => setZone(e.target.value)} />
          </label>
          <label className="block space-y-1 text-sm">
            <span className="text-ink">If a time is missed</span>
            <select
              className={input}
              value={form.missedPolicy}
              onChange={(e) => set({ missedPolicy: e.target.value as ScheduleForm["missedPolicy"] })}
            >
              <option value="skip">Skip it</option>
              <option value="run_once">Run once when back</option>
            </select>
          </label>
        </>
      ) : (
        <div className="grid grid-cols-2 gap-3">
          <label className="block space-y-1 text-sm">
            <span className="text-ink">Minutes between runs</span>
            <input className={input} inputMode="decimal" value={form.delayMinutes} onChange={(e) => set({ delayMinutes: e.target.value })} />
          </label>
          <label className="block space-y-1 text-sm">
            <span className="text-ink">Number of runs</span>
            <input className={input} inputMode="numeric" value={form.maxRuns} onChange={(e) => set({ maxRuns: e.target.value })} />
          </label>
        </div>
      )}
      <label className="block space-y-1 text-sm">
        <span className="text-ink">Limit per run in US dollars (optional)</span>
        <input className={input} inputMode="decimal" value={form.maxUsdPerRun} onChange={(e) => set({ maxUsdPerRun: e.target.value })} />
      </label>
      {grantable.length > 0 ? (
        <fieldset className="space-y-2 text-sm">
          <legend className="text-ink">Allow without asking (nobody is watching, so allow only what you mean)</legend>
          {grantable.map((tool) => (
            <label key={tool.name} className="flex items-start gap-2">
              <input
                type="checkbox"
                className="mt-1"
                aria-label={`Allow ${tool.name}`}
                checked={form.grantedTools.includes(tool.name)}
                onChange={(e) =>
                  set({
                    grantedTools: e.target.checked
                      ? [...form.grantedTools, tool.name]
                      : form.grantedTools.filter((name) => name !== tool.name),
                  })
                }
              />
              <span>
                <span className="font-mono text-xs text-ink">{tool.name}</span>
                <span className="block text-xs text-muted">{tool.description}</span>
              </span>
            </label>
          ))}
        </fieldset>
      ) : null}
      {error ? <Notice title="Not saved">{error}</Notice> : null}
      <button type="submit" className={button.primary} disabled={busy || !available}>
        {busy ? "Saving…" : "Make schedule"}
      </button>
    </form>
  );
}

/** Schedules on the dashboard. Pause and cancel stay open while the agent is off; the server enforces its own limits. */
export function AgentSchedules({
  available,
  initial,
  grantable,
}: {
  available: boolean;
  initial: AgentSchedule[];
  grantable: AgentTool[];
}) {
  const [rows, setRows] = useState(initial);
  return (
    <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
      <section aria-label="Schedules">
        {rows.length === 0 ? (
          <div className={`${card} flex min-h-64 flex-col items-center justify-center gap-4 p-6 text-center`}>
            <h2 className="font-display text-xl font-semibold text-ink">No schedules yet.</h2>
            <a
              href="#schedule-name"
              className={button.primary}
              onClick={() => document.getElementById("schedule-name")?.focus()}
            >
              Create schedule
            </a>
          </div>
        ) : (
          <ul className="space-y-4">
            {rows.map((row) => (
              <ScheduleRow
                key={row.id}
                schedule={row}
                available={available}
                onChange={(next) => setRows((current) => current.map((item) => (item.id === next.id ? next : item)))}
              />
            ))}
          </ul>
        )}
      </section>
      <NewSchedule available={available} grantable={grantable} onCreated={(row) => setRows((current) => [row, ...current])} />
    </div>
  );
}
