export type AgentStatus = { available: boolean; reason: string | null; model: string; tenant_month_usd: number };

export type AgentTool = { name: string; description: string; paid: boolean; needs_grant: boolean };

export type Conversation = {
  id: string;
  title: string | null;
  granted_tools: string[];
  tool_modes: Record<string, string>;
  approved_tools: string[];
  created_at: string;
  updated_at: string;
};

export type ToolMode = "auto" | "ask" | "check_first";

export const TOOL_MODES: { value: ToolMode; label: string }[] = [
  { value: "auto", label: "No asking" },
  { value: "check_first", label: "Check first" },
  { value: "ask", label: "Always ask" },
];

/** The whole setting with one tool changed. The API replaces the whole setting and stores no "auto". */
export function withToolMode(modes: Record<string, string>, name: string, mode: ToolMode): Record<string, string> {
  const next = { ...modes };
  delete next[name];
  return mode === "auto" ? next : { ...next, [name]: mode };
}

export type ContentBlock =
  | { type: "text"; text: string }
  | { type: "tool_use"; id: string; name: string; input?: unknown }
  | { type: "tool_result"; tool_use_id: string; content: string; is_error?: boolean };

export type AgentMessage = { seq: number; role: "user" | "assistant"; content: ContentBlock[]; created_at: string };

export type ConversationDetail = Conversation & { messages: AgentMessage[] };

export type AgentAsk = { id: string; name: string; input: unknown };

export type AgentRun = {
  id: string;
  status: string;
  asks?: AgentAsk[] | null;
  stop_reason: string | null;
  error: string | null;
  model: string;
  tool_calls: number;
  model_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  claude_usd: number;
  claude_unsettled_usd: number;
  steers_waiting?: number;
  started_at: string;
  finished_at: string | null;
};

export type AgentEvent = {
  seq: number;
  run_id: string;
  kind: string;
  data: Record<string, unknown>;
  created_at: string;
};

export type AgentAction = {
  id: string;
  run_id: string;
  tool: string;
  outcome: string;
  status_code: number | null;
  arguments: unknown;
  created_at: string;
  finished_at: string | null;
};

export type AgentAlert = {
  id: string;
  schedule_id: string;
  schedule_name: string;
  reason: string;
  created_at: string;
  read_at: string | null;
};

export type AgentSchedule = {
  id: string;
  name: string;
  prompt: string;
  cron: string;
  time_zone: string;
  missed_policy: string;
  mode: "cron" | "continuous";
  delay_seconds: number | null;
  max_runs: number | null;
  runs_done: number;
  status: "active" | "paused" | "cancelled" | "finished";
  pause_reason: string | null;
  granted_tools: string[];
  max_usd_per_run: number | null;
  max_paid_actions: number | null;
  next_run_at: string | null;
  consecutive_failures: number;
  created_at: string;
  updated_at: string;
};

export type ScheduleOccurrence = {
  id: string;
  scheduled_for: string;
  status: string;
  detail: string | null;
  conversation_id: string | null;
  run_id: string | null;
  started_at: string | null;
  finished_at: string | null;
};

export type ScheduleForm = {
  name: string;
  prompt: string;
  mode: "cron" | "continuous";
  cron: string;
  timeZone: string;
  missedPolicy: "skip" | "run_once";
  delayMinutes: string;
  maxRuns: string;
  maxUsdPerRun: string;
  grantedTools: string[];
};

/** The server refuses these on a schedule: a schedule that could make or restart schedules could multiply its spending. */
export const NOT_FOR_SCHEDULES = new Set(["create_schedule", "resume_schedule", "cancel_schedule", "forget_note"]);

function positive(text: string): number | null {
  const value = Number(text);
  return text.trim() !== "" && Number.isFinite(value) && value > 0 ? value : null;
}

/** The request body for a new schedule, or what to fix. The server checks the cron, the zone and its own limits. */
export function scheduleBody(form: ScheduleForm): { body: Record<string, unknown> } | { problem: string } {
  const name = form.name.trim();
  const prompt = form.prompt.trim();
  if (!name) return { problem: "Give the schedule a name." };
  if (!prompt) return { problem: "Say what the agent should do each time." };
  const common: Record<string, unknown> = { name, prompt, granted_tools: form.grantedTools };
  if (form.maxUsdPerRun.trim() !== "") {
    const limit = positive(form.maxUsdPerRun);
    if (limit === null) return { problem: "The limit per run must be an amount above zero." };
    common.max_usd_per_run = limit;
  }
  if (form.mode === "cron") {
    const cron = form.cron.trim();
    const zone = form.timeZone.trim();
    if (!cron) return { problem: "Say when to run, as a cron line." };
    if (!zone) return { problem: "Give a time zone, such as America/Denver." };
    return { body: { ...common, mode: "cron", cron, time_zone: zone, missed_policy: form.missedPolicy } };
  }
  const minutes = positive(form.delayMinutes);
  if (minutes === null) return { problem: "Say how many minutes to wait after each run." };
  const runs = positive(form.maxRuns);
  if (runs === null || !Number.isInteger(runs)) return { problem: "Say how many runs to do, as a whole number." };
  return { body: { ...common, mode: "continuous", delay_seconds: Math.round(minutes * 60), max_runs: runs } };
}

/** How often a schedule runs, in words. */
export function scheduleTiming(row: Pick<AgentSchedule, "mode" | "cron" | "time_zone" | "delay_seconds" | "max_runs" | "runs_done">): string {
  if (row.mode === "continuous") {
    const minutes = Math.round((row.delay_seconds ?? 0) / 60);
    return `Again and again, ${minutes} min apart: ${row.runs_done} of ${row.max_runs} runs done`;
  }
  return `${row.cron} (${row.time_zone})`;
}

/** The same text on the server and in the browser, in the zone the schedule names, so the page does not change on load. */
export function formatInZone(at: string, zone: string): string {
  const date = new Date(at);
  const options: Intl.DateTimeFormatOptions = {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  };
  try {
    return date.toLocaleString("en-US", { ...options, timeZone: zone });
  } catch {
    return date.toLocaleString("en-US", { ...options, timeZone: "UTC" });
  }
}

export type AgentNote = {
  id: string;
  text: string;
  source: "user" | "agent";
  run_id: string | null;
  created_at: string;
};

/** Who wrote a note, because the agent's own notes can be wrong. */
export function noteAuthor(note: Pick<AgentNote, "source">): string {
  return note.source === "agent" ? "Added by the agent" : "Added by you";
}

export type ClaudeCosts = {
  reconciled_usd: number;
  estimated_usd: number;
  charged_usd: number;
  reserved_for_reconciled_usd: number;
  model_calls: number;
  reconciled_calls: number;
  estimated_calls: number;
  uncertain_calls: number;
  refused_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
};

export type AgentCosts = {
  month: string;
  model: string;
  price_version: string;
  tenant_cap_usd: number | null;
  claude: ClaudeCosts;
  provider: {
    recorded_usd: number;
    jobs: number;
    jobs_with_a_record: number;
    agent_recorded_usd: number;
    agent_jobs: number;
    not_recorded: string[];
  };
};

export type TraceEvent = {
  kind: "model_call" | "tool_call";
  at: string;
  finished_at: string | null;
  state: string | null;
  model: string | null;
  reserved_usd: number | null;
  charged_usd: number | null;
  estimated: boolean | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_write_tokens: number | null;
  cache_read_tokens: number | null;
  note: string | null;
  tool: string | null;
  outcome: string | null;
  status_code: number | null;
  arguments: unknown;
  result: string | null;
  job_id: string | null;
  batch_id: string | null;
  job_status: string | null;
  provider_usd: number | null;
};

export type RunTrace = { run: AgentRun; events: TraceEvent[] };

/** The month before or after a "YYYY-MM" month. */
export function shiftMonth(month: string, by: number): string {
  const [year, number] = month.split("-").map(Number);
  const date = new Date(Date.UTC(year, number - 1 + by, 1));
  return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, "0")}`;
}

export type OutcomeCheck = { name: string; passed: boolean; detail: string };

export type OutcomePass = { job_id: string; at: string; score: number; passed: boolean; checks: OutcomeCheck[] };

export type AgentOutcome = {
  id: string;
  conversation_id: string;
  job_id: string | null;
  brief: {
    min_seconds?: number | null;
    max_seconds?: number | null;
    shape?: string;
    audio?: boolean;
    captions?: boolean;
    must_mention?: string[];
  };
  status: "watching" | "revising" | "revision_running" | "passed" | "failed" | "cancelled" | "unverifiable";
  reason: string | null;
  revisions: number;
  max_revisions: number;
  passes: OutcomePass[];
  created_at: string;
  finished_at: string | null;
};

const OUTCOME_WORDS: Record<AgentOutcome["status"], string> = {
  watching: "Waiting for the video to finish",
  revising: "Failed a check: a new video is due",
  revision_running: "Failed a check: making a new video",
  passed: "Passed every check",
  failed: "Did not pass",
  cancelled: "Cancelled",
  unverifiable: "Could not be checked",
};

export function outcomeWords(status: AgentOutcome["status"]): string {
  return OUTCOME_WORDS[status];
}

/** What the video was checked against, in words. Empty parts of the brief are left out. */
export function briefWords(brief: AgentOutcome["brief"]): string {
  const parts = [brief.shape ?? "vertical"];
  if (brief.min_seconds != null && brief.max_seconds != null) parts.push(`${brief.min_seconds} to ${brief.max_seconds} s`);
  else if (brief.min_seconds != null) parts.push(`at least ${brief.min_seconds} s`);
  else if (brief.max_seconds != null) parts.push(`at most ${brief.max_seconds} s`);
  parts.push(brief.audio === false ? "no audio check" : "audio");
  parts.push(brief.captions === false ? "no captions check" : "captions");
  if (brief.must_mention?.length) parts.push(`must say: ${brief.must_mention.join(", ")}`);
  return parts.join(" · ");
}

export type ChatItem =
  | { kind: "text"; key: string; role: "user" | "assistant" | "server"; text: string }
  | { kind: "tool"; key: string; name: string; result: string | null; isError: boolean };

// The start of the message outcomes.revision_text adds. The API stores it with the user role because the model needs that.
const REVISION_START = "Automatic check from the server, not typed by the user:";

/** One row per thing to show. A tool result arrives in the next message, so it joins the call that asked for it. */
export function chatItems(messages: AgentMessage[]): ChatItem[] {
  const items: ChatItem[] = [];
  const calls = new Map<string, Extract<ChatItem, { kind: "tool" }>>();
  for (const message of messages) {
    message.content.forEach((block, i) => {
      const key = `${message.seq}-${i}`;
      if (block.type === "text") {
        const fromServer = message.role === "user" && block.text.startsWith(REVISION_START);
        items.push({ kind: "text", key, role: fromServer ? "server" : message.role, text: block.text });
      } else if (block.type === "tool_use") {
        const item = { kind: "tool" as const, key, name: block.name, result: null, isError: false };
        calls.set(block.id, item);
        items.push(item);
      } else if (block.type === "tool_result") {
        const call = calls.get(block.tool_use_id);
        if (call) {
          call.result = block.content;
          call.isError = block.is_error === true;
        }
      }
    });
  }
  return items;
}

/** Small amounts stay readable: a Haiku message costs a fraction of a cent. */
export function formatUsd(value: number): string {
  if (value === 0) return "$0.00";
  if (Math.abs(value) < 0.0001) return "<$0.0001";
  return `$${value.toFixed(Math.abs(value) < 1 ? 4 : 2)}`;
}

/** A conversation is named by the start of the first message, on one line. */
export function titleFrom(text: string): string {
  const line = text.trim().replace(/\s+/g, " ");
  return line.length > 60 ? `${line.slice(0, 59)}…` : line;
}

/** What to tell the user when a run ended without a normal answer; null when it finished normally. */
export function runProblem(run: Pick<AgentRun, "status" | "stop_reason">, reply: string | null): string | null {
  if (run.status === "succeeded" || run.status === "running" || run.status === "waiting") return null;
  return reply ?? `This message stopped early: ${run.stop_reason ?? run.status}.`;
}

/** What a running run has done so far, in plain words, oldest first. Names and words only: events hold no tool input. */
export function progressSteps(events: AgentEvent[]): string[] {
  const steps: string[] = [];
  for (const { kind, data } of events) {
    if (kind === "model_call_started") steps.push("Thinking");
    else if (kind === "tool_started") steps.push(`Running ${String(data.tool)}`);
    else if (kind === "tool_finished") steps.push(`${String(data.tool)} ${data.ok ? "finished" : "did not work"}`);
    else if (kind === "steer_read") steps.push("Read what you added");
    else if (kind === "interrupt_requested") steps.push("Stopping before the next step");
  }
  return steps;
}

/** Words the user added that the run has not read yet. A run reads them all at once, in the order they came. */
export function unreadSteers(events: AgentEvent[]): string[] {
  const added = events.filter((event) => event.kind === "steer_received").map((event) => String(event.data.text));
  const read = events.reduce((sum, event) => sum + (event.kind === "steer_read" ? Number(event.data.count) : 0), 0);
  return added.slice(read);
}

/** The API says `detail` (a string, or a list for a validation error); this dashboard's own routes say `error`. */
export function errorText(body: unknown, fallback: string): string {
  if (typeof body === "object" && body !== null) {
    const { detail, error } = body as { detail?: unknown; error?: unknown };
    if (typeof detail === "string") return detail;
    if (typeof error === "string") return error;
  }
  return fallback;
}

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const ALLOWED: Record<string, RegExp[]> = {
  GET: [
    /^status$/,
    /^tools$/,
    /^costs$/,
    /^memory$/,
    /^conversations$/,
    new RegExp(`^schedules/${UUID}/occurrences$`, "i"),
    new RegExp(`^conversations/${UUID}$`, "i"),
    new RegExp(`^conversations/${UUID}/(runs|actions|events|outcomes)$`, "i"),
  ],
  POST: [
    /^memory$/,
    /^conversations$/,
    new RegExp(`^conversations/${UUID}/messages$`, "i"),
    new RegExp(`^conversations/${UUID}/runs/${UUID}/(answer|interrupt|steer)$`, "i"),
    new RegExp(`^conversations/${UUID}/outcomes/${UUID}/cancel$`, "i"),
    new RegExp(`^alerts/${UUID}/read$`, "i"),
    /^schedules$/,
    new RegExp(`^schedules/${UUID}/(pause|resume|cancel)$`, "i"),
  ],
  PUT: [new RegExp(`^conversations/${UUID}/(grants|tool-modes)$`, "i")],
  DELETE: [new RegExp(`^memory/${UUID}$`, "i")],
};

/** The dashboard forwards only these paths, so a crafted path cannot reach any other API route with the user's key. */
export function isAllowedAgentPath(method: string, segments: string[]): boolean {
  return (ALLOWED[method] ?? []).some((pattern) => pattern.test(segments.join("/")));
}
