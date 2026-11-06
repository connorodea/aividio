export type AgentStatus = { available: boolean; reason: string | null; model: string; tenant_month_usd: number };

export type AgentTool = { name: string; description: string; paid: boolean; needs_grant: boolean };

export type Conversation = {
  id: string;
  title: string | null;
  granted_tools: string[];
  created_at: string;
  updated_at: string;
};

export type ContentBlock =
  | { type: "text"; text: string }
  | { type: "tool_use"; id: string; name: string; input?: unknown }
  | { type: "tool_result"; tool_use_id: string; content: string; is_error?: boolean };

export type AgentMessage = { seq: number; role: "user" | "assistant"; content: ContentBlock[]; created_at: string };

export type ConversationDetail = Conversation & { messages: AgentMessage[] };

export type AgentRun = {
  id: string;
  status: string;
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
  started_at: string;
  finished_at: string | null;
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

export type ChatItem =
  | { kind: "text"; key: string; role: "user" | "assistant"; text: string }
  | { kind: "tool"; key: string; name: string; result: string | null; isError: boolean };

/** One row per thing to show. A tool result arrives in the next message, so it joins the call that asked for it. */
export function chatItems(messages: AgentMessage[]): ChatItem[] {
  const items: ChatItem[] = [];
  const calls = new Map<string, Extract<ChatItem, { kind: "tool" }>>();
  for (const message of messages) {
    message.content.forEach((block, i) => {
      const key = `${message.seq}-${i}`;
      if (block.type === "text") {
        items.push({ kind: "text", key, role: message.role, text: block.text });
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
  if (run.status === "succeeded" || run.status === "running") return null;
  return reply ?? `This message stopped early: ${run.stop_reason ?? run.status}.`;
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
    /^conversations$/,
    new RegExp(`^conversations/${UUID}$`, "i"),
    new RegExp(`^conversations/${UUID}/(runs|actions)$`, "i"),
  ],
  POST: [
    /^conversations$/,
    new RegExp(`^conversations/${UUID}/messages$`, "i"),
    new RegExp(`^alerts/${UUID}/read$`, "i"),
  ],
  PUT: [new RegExp(`^conversations/${UUID}/grants$`, "i")],
};

/** The dashboard forwards only these paths, so a crafted path cannot reach any other API route with the user's key. */
export function isAllowedAgentPath(method: string, segments: string[]): boolean {
  return (ALLOWED[method] ?? []).some((pattern) => pattern.test(segments.join("/")));
}
