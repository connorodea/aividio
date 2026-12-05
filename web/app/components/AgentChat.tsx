"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import {
  chatItems,
  errorText,
  formatUsd,
  progressSteps,
  runProblem,
  titleFrom,
  TOOL_MODES,
  unreadSteers,
  withToolMode,
  type AgentAction,
  type AgentEvent,
  type AgentOutcome,
  type AgentRun,
  type AgentTool,
  type ChatItem,
  type Conversation,
  type ConversationDetail,
  type ToolMode,
} from "@/lib/agent";
import { AgentPreview } from "./AgentPreview";
import { AgentOutcomes } from "./AgentOutcomes";
import { Notice, button, card, input } from "./ui";

const MAX_TEXT = 8000;
const POLL_MS = 2000;
const EVENT_PAGE = 200;
const OUTCOME_POLL_MS = 5000;
// These change the transcript, so a poll that sees one also reads the messages again.
const TRANSCRIPT_KINDS = new Set(["assistant_text", "tool_finished", "steer_read"]);

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api/agent/${path}`, {
    ...init,
    ...(init?.body ? { headers: { "Content-Type": "application/json" } } : {}),
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new Error(errorText(body, `The server answered ${res.status}.`));
  return body as T;
}

// Model and tool text is shown as plain text only: it can quote a document or a web page, so it is never markup or links.
function Item({ item }: { item: ChatItem }) {
  if (item.kind === "text") {
    if (item.role === "server") {
      return (
        <details className="text-sm text-muted" data-testid="agent-server">
          <summary className="cursor-pointer select-none">The server asked for a new video</summary>
          <p className="mt-1 whitespace-pre-wrap break-words rounded-lg bg-sunken p-3 font-mono text-xs">{item.text}</p>
        </details>
      );
    }
    const mine = item.role === "user";
    return (
      <div className={mine ? "flex justify-end" : "flex"} data-testid={`agent-${item.role}`}>
        <p
          className={`max-w-[85%] whitespace-pre-wrap break-words rounded-2xl px-4 py-2.5 text-[15px] ${
            mine ? "bg-accent text-on-accent" : "bg-sunken text-ink"
          }`}
        >
          {item.text}
        </p>
      </div>
    );
  }
  return (
    <details className="text-sm text-muted" data-testid="agent-tool">
      <summary className="cursor-pointer select-none">
        <span className="font-mono">{item.name}</span>
        {item.isError ? <span className="ml-2 text-danger">did not work</span> : null}
        {item.result === null ? <span className="ml-2">no result</span> : null}
      </summary>
      {item.result !== null ? (
        <pre className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-sunken p-3 font-mono text-xs">
          {item.result}
        </pre>
      ) : null}
    </details>
  );
}

function RunHistory({ runs, actions }: { runs: AgentRun[]; actions: AgentAction[] }) {
  return (
    <section aria-labelledby="agent-runs" className={`${card} p-5`}>
      <h2 id="agent-runs" className="font-display text-lg font-semibold">
        Run history
      </h2>
      {runs.length === 0 ? (
        <p className="mt-2 text-sm text-muted">Each message you send appears here with what it did and cost.</p>
      ) : (
        <ul className="mt-3 divide-y divide-line">
          {runs.map((run) => {
            const done = actions.filter((action) => action.run_id === run.id);
            return (
              <li key={run.id} className="py-3 text-sm" data-testid="agent-run">
                <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
                  <span className="font-medium">{run.status}</span>
                  {run.stop_reason ? <span className="text-muted">{run.stop_reason}</span> : null}
                  <span className="text-muted">{new Date(run.started_at).toLocaleString()}</span>
                  <span className="text-muted">
                    {run.model_calls} model / {run.tool_calls} tool calls
                  </span>
                  <span className="text-muted">
                    {run.input_tokens + run.cache_read_tokens + run.cache_write_tokens} in / {run.output_tokens} out
                  </span>
                  <span className="ml-auto font-mono">{formatUsd(run.claude_usd)}</span>
                </div>
                {run.claude_unsettled_usd > 0 ? (
                  <p className="mt-1 text-warn">
                    {formatUsd(run.claude_unsettled_usd)} still reserved: the final charge is not known.
                  </p>
                ) : null}
                {run.error ? <p className="mt-1 text-danger">{run.error}</p> : null}
                {done.length > 0 ? (
                  <ul className="mt-2 space-y-1 font-mono text-xs text-muted">
                    {done.map((action) => (
                      <li key={action.id} className="break-words" data-testid="agent-action">
                        {action.tool}: {action.outcome} {JSON.stringify(action.arguments)}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

export function AgentChat({
  available,
  grantable,
  allTools,
  initial,
  initialRuns,
  initialActions,
  initialOutcomes,
}: {
  available: boolean;
  grantable: AgentTool[];
  allTools: AgentTool[];
  initial: ConversationDetail | null;
  initialRuns: AgentRun[];
  initialActions: AgentAction[];
  initialOutcomes: AgentOutcome[];
}) {
  const router = useRouter();
  const [detail, setDetail] = useState(initial);
  const [runs, setRuns] = useState(initialRuns);
  const [actions, setActions] = useState(initialActions);
  const [outcomes, setOutcomes] = useState(initialOutcomes);
  const [text, setText] = useState("");
  const [sending, setSending] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [savingGrants, setSavingGrants] = useState(false);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [outOfTouch, setOutOfTouch] = useState(false);
  const [stopAsked, setStopAsked] = useState<string | null>(null);
  const [steering, setSteering] = useState(false);
  const lastSeq = useRef(0);
  const logRef = useRef<HTMLDivElement>(null);

  const items = chatItems(detail?.messages ?? []);
  const running = sending === null && runs[0]?.status === "running" ? runs[0] : null;
  const waiting = sending === null && runs[0]?.status === "waiting" ? runs[0] : null;
  const conversationId = detail?.id ?? null;
  const followedRunId = running?.id ?? null;
  const runEvents = events.filter((event) => event.run_id === followedRunId);
  const steps = progressSteps(runEvents);
  const unread = unreadSteers(runEvents);
  const checking = outcomes.some((outcome) => outcome.finished_at === null);
  const stopping = (running !== null && running.id === stopAsked) || runEvents.some((e) => e.kind === "interrupt_requested");

  useEffect(() => {
    const log = logRef.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [items.length, sending, unread.length]);

  const reload = useCallback(async (id: string) => {
    const [nextDetail, nextRuns, nextActions, nextOutcomes] = await Promise.all([
      call<ConversationDetail>(`conversations/${id}`),
      call<AgentRun[]>(`conversations/${id}/runs`),
      call<AgentAction[]>(`conversations/${id}/actions`),
      call<AgentOutcome[]>(`conversations/${id}/outcomes`),
    ]);
    setDetail(nextDetail);
    setRuns(nextRuns);
    setActions(nextActions);
    setOutcomes(nextOutcomes);
  }, []);

  // Follow the running run, also after a reload or from a second tab. One request at a time; the next waits for the last.
  useEffect(() => {
    if (conversationId === null || followedRunId === null) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let behind = false;
    async function poll(id: string, runId: string) {
      try {
        const fresh: AgentEvent[] = [];
        for (;;) {
          const page = await call<AgentEvent[]>(
            `conversations/${id}/events?after=${lastSeq.current}&limit=${EVENT_PAGE}`,
          );
          if (stopped) return;
          fresh.push(...page);
          if (page.length > 0) lastSeq.current = page[page.length - 1].seq;
          if (page.length < EVENT_PAGE) break;
        }
        failures = 0;
        setOutOfTouch(false);
        const mine = fresh.filter((event) => event.run_id === runId);
        if (mine.length > 0) setEvents((known) => [...known, ...mine]);
        const finished = mine.find((event) => event.kind === "run_finished");
        if (finished) {
          const { status, stop_reason, reply } = finished.data as {
            status: string;
            stop_reason: string | null;
            reply: string | null;
          };
          setProblem(runProblem({ status, stop_reason }, reply));
        }
        // The cursor has moved past these events, so a read that fails is tried again on the next poll.
        behind ||= mine.some((event) => event.kind === "waiting" || event.kind === "run_finished" || TRANSCRIPT_KINDS.has(event.kind));
        if (behind) {
          await reload(id);
          behind = false;
        }
        if (finished) router.refresh();
      } catch {
        // The run goes on without this page, so a lost poll changes nothing. Say so only when it keeps happening.
        failures += 1;
        if (!stopped && failures >= 3) setOutOfTouch(true);
      }
      if (!stopped) timer = setTimeout(() => void poll(id, runId), POLL_MS);
    }
    void poll(conversationId, followedRunId);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [conversationId, followedRunId, reload, router]);

  // A video check can go on long after its run: the job renders, then the server may start a revision run nobody asked
  // for here. While no run is followed, read again until the check closes; a revision run then starts the follow above.
  useEffect(() => {
    if (conversationId === null || !checking || followedRunId !== null || sending !== null) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function poll(id: string) {
      await reload(id).catch(() => undefined); // the check goes on without this page; the next read tries again
      if (!stopped) timer = setTimeout(() => void poll(id), OUTCOME_POLL_MS);
    }
    timer = setTimeout(() => void poll(conversationId), OUTCOME_POLL_MS);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [conversationId, checking, followedRunId, sending, reload]);

  async function send(event?: FormEvent) {
    event?.preventDefault();
    const words = text.trim();
    if (!words || sending !== null || steering || waiting || stopping) return;
    if (running) {
      await steer(running.id, words);
      return;
    }
    setSending(words);
    setProblem(null);
    setText("");
    let id = detail?.id ?? null;
    try {
      if (id === null) {
        const created = await call<Conversation>("conversations", {
          method: "POST",
          body: JSON.stringify({ title: titleFrom(words) }),
        });
        id = created.id;
        setDetail({ ...created, messages: [] });
      }
      // Sent once, never retried: a repeat could start a second paid video.
      await call<{ run: AgentRun; reply: null }>(`conversations/${id}/messages?wait=false`, {
        method: "POST",
        body: JSON.stringify({ text: words }),
      });
      await reload(id).catch(() => setProblem("Message accepted. Refresh to see the latest run."));
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The message did not go through.");
      setText((now) => now || words);
      if (id !== null) await reload(id).catch(() => undefined);
      return;
    } finally {
      setSending(null);
    }
    if (id !== initial?.id) router.replace(`/agent?c=${id}`);
    else router.refresh();
  }

  async function steer(runId: string, words: string) {
    if (!detail) return;
    setProblem(null);
    setText("");
    setSteering(true);
    try {
      // Sent once, never retried: the same words twice would reach the model twice. The poll shows them from the event.
      await call<AgentRun>(`conversations/${detail.id}/runs/${runId}/steer`, {
        method: "POST",
        body: JSON.stringify({ text: words }),
      });
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "That did not reach the agent.");
      setText((now) => now || words);
    } finally {
      setSteering(false);
    }
  }

  async function stop(runId: string) {
    if (!detail) return;
    setStopAsked(runId);
    setProblem(null);
    try {
      await call<AgentRun>(`conversations/${detail.id}/runs/${runId}/interrupt`, { method: "POST" });
      // A waiting run ends at once and no poll is following it.
      await reload(detail.id);
    } catch (error) {
      setStopAsked(null);
      setProblem(error instanceof Error ? error.message : "The stop did not go through.");
      await reload(detail.id).catch(() => undefined);
    }
  }

  async function answer(approve: boolean) {
    if (!detail || !waiting) return;
    setSending(approve ? "Yes, go ahead." : "No, do not do that.");
    setProblem(null);
    try {
      // Sent once, never retried: a repeat could run the tool twice, and the server refuses a second answer.
      await call<{ run: AgentRun; reply: null }>(
        `conversations/${detail.id}/runs/${waiting.id}/answer?wait=false`,
        { method: "POST", body: JSON.stringify({ approve }) },
      );
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The answer did not go through.");
    } finally {
      await reload(detail.id).catch(() => undefined);
      setSending(null);
    }
  }

  async function changeMode(name: string, mode: ToolMode) {
    if (!detail) return;
    setSavingGrants(true);
    setProblem(null);
    try {
      const saved = await call<ConversationDetail>(`conversations/${detail.id}/tool-modes`, {
        method: "PUT",
        body: JSON.stringify({ modes: withToolMode(detail.tool_modes, name, mode) }),
      });
      setDetail({ ...detail, tool_modes: saved.tool_modes, approved_tools: saved.approved_tools });
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The change was not saved.");
    } finally {
      setSavingGrants(false);
    }
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      void send();
    }
  }

  async function toggleGrant(name: string, on: boolean) {
    if (!detail) return;
    const tools = on ? [...detail.granted_tools, name] : detail.granted_tools.filter((tool) => tool !== name);
    setSavingGrants(true);
    setProblem(null);
    try {
      const saved = await call<ConversationDetail>(`conversations/${detail.id}/grants`, {
        method: "PUT",
        body: JSON.stringify({ tools }),
      });
      setDetail({ ...detail, granted_tools: saved.granted_tools });
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The change was not saved.");
    } finally {
      setSavingGrants(false);
    }
  }

  const preview = outcomes.find((row) => row.job_id);
  return (
    <div className="min-w-0 space-y-6">
      <AgentPreview key={preview?.job_id ?? "empty"} outcome={preview} canCompose={available && sending === null && !steering && !stopping}
        onCue={(cue) => {
          const next = text + (text ? " " : "") + cue;
          if (next.length > MAX_TEXT) {
            setProblem("Shorten your message before adding a playback time.");
          } else {
            setText(next);
          }
          document.getElementById("agent-text")?.focus();
        }} />
      <section aria-label="Chat" className={`${card} flex flex-col`}>
        <div ref={logRef} role="log" aria-live="polite" className="max-h-[32rem] min-h-48 space-y-3 overflow-y-auto p-5">
          {items.length === 0 && sending === null ? (
            <p className="text-sm text-muted">
              {available ? "Try: Make a video about how tides work." : "No messages to show."}
            </p>
          ) : null}
          {items.map((item) => (
            <Item key={item.key} item={item} />
          ))}
          {sending !== null ? (
            <>
              <Item item={{ kind: "text", key: "sending", role: "user", text: sending }} />
              <p className="text-sm text-muted" data-testid="agent-waiting">
                Sending.
              </p>
            </>
          ) : null}
          {unread.map((words, index) => (
            <div key={`${index}-${words}`} className="flex flex-col items-end gap-1" data-testid="agent-unread">
              <p className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl bg-accent px-4 py-2.5 text-[15px] text-on-accent">
                {words}
              </p>
              <span className="text-xs text-muted">The agent reads this before its next step.</span>
            </div>
          ))}
        </div>
        {running ? (
          <div className="space-y-2 border-t border-line px-5 py-3 text-sm text-muted" data-testid="agent-running">
            <div className="flex items-center justify-between gap-3">
              <span>
                {stopping
                  ? "Stopping. A model call already started finishes first and is still charged."
                  : "Working on it. You can leave this page and come back, or add to the request below."}
              </span>
              <button
                type="button"
                disabled={stopping}
                className={`${button.secondary} disabled:opacity-50`}
                onClick={() => void stop(running.id)}
              >
                Stop
              </button>
            </div>
            {steps.length > 0 ? (
              <ol className="space-y-0.5 font-mono text-xs">
                {steps.slice(-6).map((step, index) => (
                  <li key={`${index}-${step}`} data-testid="agent-step">
                    {step}
                  </li>
                ))}
              </ol>
            ) : null}
            {outOfTouch ? <p className="text-warn">Cannot reach the server. Still trying; the run goes on without this page.</p> : null}
          </div>
        ) : null}
        {waiting ? (
          <div className="space-y-3 border-t border-line px-5 py-4" data-testid="agent-ask">
            <p className="text-sm font-medium">The agent is waiting for your answer. It wants to run:</p>
            <ul className="space-y-2">
              {(waiting.asks ?? []).map((ask) => (
                <li key={ask.id} className="rounded-lg bg-sunken p-3 text-sm">
                  <span className="font-mono font-medium">{ask.name}</span>
                  <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-xs text-muted">
                    {JSON.stringify(ask.input, null, 2)}
                  </pre>
                </li>
              ))}
            </ul>
            <div className="flex flex-wrap gap-2">
              <button type="button" disabled={!available} className={`${button.primary} disabled:opacity-50`} onClick={() => void answer(true)}>
                Yes, run it
              </button>
              <button type="button" disabled={!available} className={`${button.secondary} disabled:opacity-50`} onClick={() => void answer(false)}>
                No
              </button>
              <button type="button" className={`${button.secondary} disabled:opacity-50`} onClick={() => void stop(waiting.id)}>
                Stop
              </button>
            </div>
          </div>
        ) : null}
        {problem ? (
          <div className="px-5 pb-3" data-testid="agent-problem">
            <Notice tone="warn">{problem}</Notice>
          </div>
        ) : null}
        <form onSubmit={send} className="flex items-end gap-2 border-t border-line p-3">
          <label htmlFor="agent-text" className="sr-only">
            Message
          </label>
          <textarea
            id="agent-text"
            rows={2}
            maxLength={MAX_TEXT}
            value={text}
            disabled={!available || sending !== null || steering || stopping}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={onKeyDown}
            placeholder={!available ? "The agent is off" : running ? "Add to what the agent is doing" : "Ask the agent"}
            className={`${input} resize-y`}
          />
          <button
            type="submit"
            disabled={!available || sending !== null || steering || stopping || waiting !== null || !text.trim()}
            className={`${button.primary} disabled:opacity-50`}
          >
            {running ? "Add to run" : "Send"}
          </button>
        </form>
      </section>

      {detail && grantable.length > 0 ? (
        <section aria-labelledby="agent-grants" className={`${card} p-5`}>
          <h2 id="agent-grants" className="font-display text-lg font-semibold">
            Allowed in this conversation
          </h2>
          <p className="mt-1 text-sm text-muted">These cannot be undone, so the agent asks first unless you allow them.</p>
          <ul className="mt-3 space-y-2">
            {grantable.map((tool) => (
              <li key={tool.name}>
                <label className="flex items-start gap-2 text-sm">
                  <input
                    type="checkbox"
                    className="mt-0.5"
                    disabled={savingGrants}
                    checked={detail.granted_tools.includes(tool.name)}
                    onChange={(event) => void toggleGrant(tool.name, event.target.checked)}
                    aria-label={`Allow ${tool.name}`}
                  />
                  <span>
                    <span className="font-mono">{tool.name}</span>
                    <span className="ml-2 text-muted">{tool.description}</span>
                  </span>
                </label>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {detail ? (
        <section aria-labelledby="agent-modes" className={`${card} p-5`}>
          <details>
            <summary className="cursor-pointer select-none">
              <h2 id="agent-modes" className="inline font-display text-lg font-semibold">
                When to ask you first
              </h2>
            </summary>
            <p className="mt-2 text-sm text-muted">
              For this conversation. Always ask stops at every call. Check first stops once, then a yes covers the rest
              of this conversation. A yes also allows a tool from the list above for that call.
            </p>
            <ul className="mt-3 space-y-2">
              {allTools.map((tool) => (
                <li key={tool.name} className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <label htmlFor={`mode-${tool.name}`} className="font-mono">
                    {tool.name}
                  </label>
                  <select
                    id={`mode-${tool.name}`}
                    className={`${input} w-auto`}
                    disabled={savingGrants}
                    value={detail.tool_modes[tool.name] ?? "auto"}
                    onChange={(event) => void changeMode(tool.name, event.target.value as ToolMode)}
                  >
                    {TOOL_MODES.map((mode) => (
                      <option key={mode.value} value={mode.value}>
                        {mode.label}
                      </option>
                    ))}
                  </select>
                </li>
              ))}
            </ul>
          </details>
        </section>
      ) : null}

      {detail ? (
        <AgentOutcomes
          conversationId={detail.id}
          outcomes={outcomes}
          onChange={(row) => setOutcomes((rows) => rows.map((old) => (old.id === row.id ? row : old)))}
        />
      ) : null}

      {detail ? <RunHistory runs={runs} actions={actions} /> : null}
    </div>
  );
}
