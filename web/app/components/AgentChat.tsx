"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import {
  chatItems,
  errorText,
  formatUsd,
  runProblem,
  titleFrom,
  TOOL_MODES,
  withToolMode,
  type AgentAction,
  type AgentRun,
  type AgentTool,
  type ChatItem,
  type ConversationDetail,
  type ToolMode,
} from "@/lib/agent";
import { Notice, button, card, input } from "./ui";

const MAX_TEXT = 8000;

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
}: {
  available: boolean;
  grantable: AgentTool[];
  allTools: AgentTool[];
  initial: ConversationDetail | null;
  initialRuns: AgentRun[];
  initialActions: AgentAction[];
}) {
  const router = useRouter();
  const [detail, setDetail] = useState(initial);
  const [runs, setRuns] = useState(initialRuns);
  const [actions, setActions] = useState(initialActions);
  const [text, setText] = useState("");
  const [sending, setSending] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [savingGrants, setSavingGrants] = useState(false);
  const logRef = useRef<HTMLDivElement>(null);

  const items = chatItems(detail?.messages ?? []);
  const running = sending === null && runs[0]?.status === "running";
  const waiting = sending === null && runs[0]?.status === "waiting" ? runs[0] : null;

  useEffect(() => {
    const log = logRef.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [items.length, sending]);

  async function reload(id: string) {
    const [nextDetail, nextRuns, nextActions] = await Promise.all([
      call<ConversationDetail>(`conversations/${id}`),
      call<AgentRun[]>(`conversations/${id}/runs`),
      call<AgentAction[]>(`conversations/${id}/actions`),
    ]);
    setDetail(nextDetail);
    setRuns(nextRuns);
    setActions(nextActions);
  }

  async function send(event?: FormEvent) {
    event?.preventDefault();
    const words = text.trim();
    if (!words || sending !== null || running || waiting) return;
    setSending(words);
    setProblem(null);
    setText("");
    let id = detail?.id ?? null;
    try {
      if (id === null) {
        id = (await call<ConversationDetail>("conversations", {
          method: "POST",
          body: JSON.stringify({ title: titleFrom(words) }),
        })).id;
      }
      // Sent once, never retried: a repeat could start a second paid video.
      const turn = await call<{ run: AgentRun; reply: string | null }>(`conversations/${id}/messages`, {
        method: "POST",
        body: JSON.stringify({ text: words }),
      });
      setProblem(runProblem(turn.run, turn.reply));
      await reload(id);
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The message did not go through.");
      if (id !== null) await reload(id).catch(() => undefined);
    } finally {
      setSending(null);
    }
    if (id !== null && id !== detail?.id) router.replace(`/agent?c=${id}`);
    else router.refresh();
  }

  async function answer(approve: boolean) {
    if (!detail || !waiting) return;
    setSending(approve ? "Yes, go ahead." : "No, do not do that.");
    setProblem(null);
    try {
      // Sent once, never retried: a repeat could run the tool twice, and the server refuses a second answer.
      const turn = await call<{ run: AgentRun; reply: string | null }>(
        `conversations/${detail.id}/runs/${waiting.id}/answer`,
        { method: "POST", body: JSON.stringify({ approve }) },
      );
      setProblem(runProblem(turn.run, turn.reply));
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The answer did not go through.");
    } finally {
      await reload(detail.id).catch(() => undefined);
      setSending(null);
    }
    router.refresh();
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

  return (
    <div className="min-w-0 space-y-6">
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
                Working on it. This can take a minute or two.
              </p>
            </>
          ) : null}
        </div>
        {running ? (
          <div className="flex items-center justify-between gap-3 border-t border-line px-5 py-3 text-sm text-muted">
            <span>Still answering the last message.</span>
            <button type="button" className={button.secondary} onClick={() => detail && void reload(detail.id).catch(() => undefined)}>
              Check again
            </button>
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
            <div className="flex gap-2">
              <button type="button" disabled={!available} className={`${button.primary} disabled:opacity-50`} onClick={() => void answer(true)}>
                Yes, run it
              </button>
              <button type="button" disabled={!available} className={`${button.secondary} disabled:opacity-50`} onClick={() => void answer(false)}>
                No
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
            disabled={!available || sending !== null}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={onKeyDown}
            placeholder={available ? "Ask the agent" : "The agent is off"}
            className={`${input} resize-y`}
          />
          <button
            type="submit"
            disabled={!available || sending !== null || running || waiting !== null || !text.trim()}
            className={`${button.primary} disabled:opacity-50`}
          >
            Send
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

      {detail ? <RunHistory runs={runs} actions={actions} /> : null}
    </div>
  );
}
