import { expect, test } from "@playwright/test";
import {
  briefWords,
  chatItems,
  errorText,
  formatInZone,
  formatUsd,
  isAllowedAgentPath,
  noteAuthor,
  outcomeWords,
  progressSteps,
  runProblem,
  scheduleBody,
  scheduleTiming,
  shiftMonth,
  titleFrom,
  unreadSteers,
  withToolMode,
  type AgentEvent,
  type AgentMessage,
  type ScheduleForm,
} from "../lib/agent";

const ID = "6f1c2b3a-1111-4222-8333-444455556666";

function message(seq: number, role: AgentMessage["role"], content: AgentMessage["content"]): AgentMessage {
  return { seq, role, content, created_at: "2026-10-31T00:00:00Z" };
}

test("a tool result joins the call that asked for it and shows no second row", () => {
  const items = chatItems([
    message(1, "user", [{ type: "text", text: "Make it" }]),
    message(2, "assistant", [
      { type: "text", text: "Starting" },
      { type: "tool_use", id: "t1", name: "create_job" },
      { type: "tool_use", id: "t2", name: "cancel_job" },
    ]),
    message(3, "user", [
      { type: "tool_result", tool_use_id: "t1", content: "{\"id\":1}" },
      { type: "tool_result", tool_use_id: "t2", content: "error: not allowed", is_error: true },
    ]),
    message(4, "assistant", [{ type: "text", text: "Done" }]),
  ]);
  expect(items.map((item) => item.kind)).toEqual(["text", "text", "tool", "tool", "text"]);
  expect(items[2]).toMatchObject({ name: "create_job", result: "{\"id\":1}", isError: false });
  expect(items[3]).toMatchObject({ name: "cancel_job", result: "error: not allowed", isError: true });
  expect(new Set(items.map((item) => item.key)).size).toBe(items.length);
});

test("a call whose result never came stays visible as unanswered", () => {
  const [item] = chatItems([message(1, "assistant", [{ type: "tool_use", id: "t1", name: "get_job" }])]);
  expect(item).toMatchObject({ result: null, isError: false });
});

test("the dashboard can mark an alert read but cannot forward anything else under alerts", () => {
  expect(isAllowedAgentPath("POST", ["alerts", ID, "read"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["alerts", "..", "read"])).toBe(false);
  expect(isAllowedAgentPath("DELETE", ["alerts", ID])).toBe(false);
  expect(isAllowedAgentPath("GET", ["alerts"])).toBe(false);
});

test("the memory section can read, add and delete notes and nothing else", () => {
  expect(isAllowedAgentPath("GET", ["memory"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["memory"])).toBe(true);
  expect(isAllowedAgentPath("DELETE", ["memory", ID])).toBe(true);
  expect(isAllowedAgentPath("DELETE", ["memory"])).toBe(false);
  expect(isAllowedAgentPath("DELETE", ["memory", ".."])).toBe(false);
  expect(isAllowedAgentPath("DELETE", ["conversations", ID])).toBe(false);
  expect(noteAuthor({ source: "agent" })).toBe("Added by the agent");
  expect(noteAuthor({ source: "user" })).toBe("Added by you");
});

test("the cost screen can read costs, and months step across a year", () => {
  expect(isAllowedAgentPath("GET", ["costs"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["costs"])).toBe(false);
  expect(shiftMonth("2026-01", -1)).toBe("2025-12");
  expect(shiftMonth("2026-12", 1)).toBe("2027-01");
  expect(shiftMonth("2026-10", 1)).toBe("2026-11");
});

test("small costs stay readable", () => {
  expect(formatUsd(0)).toBe("$0.00");
  expect(formatUsd(0.00001)).toBe("<$0.0001");
  expect(formatUsd(0.0123)).toBe("$0.0123");
  expect(formatUsd(12.5)).toBe("$12.50");
});

test("a title is one short line", () => {
  expect(titleFrom("  make a\n video ")).toBe("make a video");
  const long = titleFrom("x".repeat(200));
  expect(long).toHaveLength(60);
  expect(long.endsWith("…")).toBe(true);
});

test("only a run that stopped early is a problem", () => {
  expect(runProblem({ status: "succeeded", stop_reason: "end_turn" }, "Hi")).toBeNull();
  expect(runProblem({ status: "running", stop_reason: null }, null)).toBeNull();
  expect(runProblem({ status: "stopped", stop_reason: "budget" }, "Budget used up.")).toBe("Budget used up.");
  expect(runProblem({ status: "failed", stop_reason: "failed" }, null)).toContain("failed");
});

test("error text prefers what the server said", () => {
  expect(errorText({ detail: "busy" }, "x")).toBe("busy");
  expect(errorText({ error: "bad" }, "x")).toBe("bad");
  expect(errorText({ detail: [{ msg: "no" }] }, "x")).toBe("x");
  expect(errorText(null, "x")).toBe("x");
});

test("the dashboard forwards only the agent's own paths", () => {
  expect(isAllowedAgentPath("GET", ["status"])).toBe(true);
  expect(isAllowedAgentPath("GET", ["conversations", ID, "runs"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "messages"])).toBe(true);
  expect(isAllowedAgentPath("PUT", ["conversations", ID, "grants"])).toBe(true);
  expect(isAllowedAgentPath("PUT", ["conversations", ID])).toBe(false);
  expect(isAllowedAgentPath("DELETE", ["conversations", ID])).toBe(false);
  expect(isAllowedAgentPath("GET", ["conversations", "..", "..", "account"])).toBe(false);
  expect(isAllowedAgentPath("GET", ["conversations", `${ID}%2F..`])).toBe(false);
  expect(isAllowedAgentPath("POST", ["conversations", "x", "messages"])).toBe(false);
});

test("the dashboard reaches only the schedule routes it uses", () => {
  expect(isAllowedAgentPath("POST", ["schedules"])).toBe(true);
  expect(isAllowedAgentPath("GET", ["schedules", ID, "occurrences"])).toBe(true);
  for (const action of ["pause", "resume", "cancel"]) expect(isAllowedAgentPath("POST", ["schedules", ID, action])).toBe(true);
  expect(isAllowedAgentPath("POST", ["schedules", ID, "delete"])).toBe(false);
  expect(isAllowedAgentPath("GET", ["schedules", ID, "pause"])).toBe(false);
  expect(isAllowedAgentPath("POST", ["schedules", "..", "pause"])).toBe(false);
});

const FORM: ScheduleForm = {
  name: " Tides ",
  prompt: " Make one ",
  mode: "cron",
  cron: " 0 9 * * 1 ",
  timeZone: " America/Denver ",
  missedPolicy: "run_once",
  delayMinutes: "5",
  maxRuns: "3",
  maxUsdPerRun: "",
  grantedTools: ["cancel_job"],
};

test("a cron schedule sends only what its mode allows, because the server refuses the rest", () => {
  expect(scheduleBody(FORM)).toEqual({
    body: {
      name: "Tides",
      prompt: "Make one",
      granted_tools: ["cancel_job"],
      mode: "cron",
      cron: "0 9 * * 1",
      time_zone: "America/Denver",
      missed_policy: "run_once",
    },
  });
});

test("a continuous schedule sends seconds and runs, and no cron", () => {
  expect(scheduleBody({ ...FORM, mode: "continuous", delayMinutes: "1.5", maxUsdPerRun: "0.25" })).toEqual({
    body: {
      name: "Tides",
      prompt: "Make one",
      granted_tools: ["cancel_job"],
      max_usd_per_run: 0.25,
      mode: "continuous",
      delay_seconds: 90,
      max_runs: 3,
    },
  });
});

test("an incomplete schedule says what to fix and sends nothing", () => {
  const problem = (change: Partial<ScheduleForm>) => {
    const built = scheduleBody({ ...FORM, ...change });
    return "problem" in built ? built.problem : null;
  };
  expect(problem({ name: "  " })).toContain("name");
  expect(problem({ prompt: "" })).toContain("should do");
  expect(problem({ cron: "" })).toContain("cron");
  expect(problem({ timeZone: "" })).toContain("time zone");
  expect(problem({ maxUsdPerRun: "-1" })).toContain("above zero");
  expect(problem({ maxUsdPerRun: "abc" })).toContain("above zero");
  expect(problem({ mode: "continuous", delayMinutes: "0" })).toContain("minutes");
  expect(problem({ mode: "continuous", maxRuns: "1.5" })).toContain("whole number");
  expect(problem({ mode: "continuous", maxRuns: "" })).toContain("whole number");
});

test("timing reads in words and a time reads in the schedule's zone", () => {
  expect(scheduleTiming({ mode: "cron", cron: "0 9 * * 1", time_zone: "UTC", delay_seconds: null, max_runs: null, runs_done: 0 })).toBe(
    "0 9 * * 1 (UTC)",
  );
  expect(scheduleTiming({ mode: "continuous", cron: "", time_zone: "UTC", delay_seconds: 300, max_runs: 4, runs_done: 1 })).toBe(
    "Again and again, 5 min apart: 1 of 4 runs done",
  );
  expect(formatInZone("2026-11-02T16:00:00Z", "America/Denver")).toContain("9:00");
  expect(formatInZone("2026-11-02T16:00:00Z", "Not/AZone")).toContain("UTC");
});

test("the dashboard can answer a waiting run and save modes, and nothing near them", () => {
  expect(isAllowedAgentPath("POST", ["conversations", ID, "runs", ID, "answer"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "runs", "..", "answer"])).toBe(false);
  expect(isAllowedAgentPath("GET", ["conversations", ID, "runs", ID, "answer"])).toBe(false);
  expect(isAllowedAgentPath("PUT", ["conversations", ID, "tool-modes"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "tool-modes"])).toBe(false);
});

test("a waiting run is not a problem, and auto is not stored", () => {
  expect(runProblem({ status: "waiting", stop_reason: null }, "I need your answer.")).toBeNull();
  expect(withToolMode({ create_job: "ask" }, "list_jobs", "check_first")).toEqual({ create_job: "ask", list_jobs: "check_first" });
  expect(withToolMode({ create_job: "ask" }, "create_job", "auto")).toEqual({});
});

const event = (seq: number, kind: string, data: Record<string, unknown> = {}): AgentEvent => ({
  seq,
  run_id: ID,
  kind,
  data,
  created_at: "2026-11-01T00:00:00Z",
});

test("the chat can follow, stop and steer a run, and nothing nearby", () => {
  expect(isAllowedAgentPath("GET", ["conversations", ID, "events"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "events"])).toBe(false);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "runs", ID, "interrupt"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "runs", ID, "steer"])).toBe(true);
  expect(isAllowedAgentPath("GET", ["conversations", ID, "runs", ID, "steer"])).toBe(false);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "runs", "..", "steer"])).toBe(false);
});

test("a run's progress reads in plain words and skips what the transcript shows", () => {
  expect(
    progressSteps([
      event(1, "run_started", { text: "hello" }),
      event(2, "model_call_started", { call: 1 }),
      event(3, "model_call_finished"),
      event(4, "tool_started", { tool: "list_jobs" }),
      event(5, "tool_finished", { tool: "list_jobs", ok: true }),
      event(6, "tool_started", { tool: "create_job" }),
      event(7, "tool_finished", { tool: "create_job", ok: false }),
      event(8, "assistant_text", { text: "done" }),
      event(9, "steer_read", { count: 1 }),
      event(10, "interrupt_requested"),
    ]),
  ).toEqual([
    "Thinking",
    "Running list_jobs",
    "list_jobs finished",
    "Running create_job",
    "create_job did not work",
    "Read what you added",
    "Stopping before the next step",
  ]);
});

test("added words stay on screen only until the run has read them", () => {
  const first = event(1, "steer_received", { text: "shorter" });
  const second = event(2, "steer_received", { text: "calmer" });
  expect(unreadSteers([])).toEqual([]);
  expect(unreadSteers([first, second])).toEqual(["shorter", "calmer"]);
  expect(unreadSteers([first, event(2, "steer_read", { count: 1 }), event(3, "steer_received", { text: "calmer" })])).toEqual([
    "calmer",
  ]);
  expect(unreadSteers([first, second, event(3, "steer_read", { count: 2 })])).toEqual([]);
});

test("a video check's routes pass the proxy, and nothing near them does", () => {
  expect(isAllowedAgentPath("GET", ["conversations", ID, "outcomes"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "outcomes", ID, "cancel"])).toBe(true);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "outcomes", "..", "cancel"])).toBe(false);
  expect(isAllowedAgentPath("DELETE", ["conversations", ID, "outcomes", ID])).toBe(false);
  expect(isAllowedAgentPath("POST", ["conversations", ID, "outcomes"])).toBe(false);
});

test("a brief reads in words and leaves out what it does not ask for", () => {
  expect(briefWords({})).toBe("vertical · audio · captions");
  expect(briefWords({ shape: "square", audio: false, captions: false })).toBe("square · no audio check · no captions check");
  expect(briefWords({ min_seconds: 10, max_seconds: 60, must_mention: ["tides", "moon"] })).toBe(
    "vertical · 10 to 60 s · audio · captions · must say: tides, moon",
  );
  expect(briefWords({ max_seconds: 60 })).toContain("at most 60 s");
  expect(outcomeWords("revision_running")).toContain("making a new video");
});

test("the server's revision message is not shown as the user's words, and a user's own is", () => {
  const text = (body: string, seq: number): AgentMessage => ({
    seq,
    role: "user",
    created_at: "",
    content: [{ type: "text", text: body }],
  });
  const items = chatItems([
    text("Automatic check from the server, not typed by the user: revision 1 of 2.", 1),
    text("Is this an Automatic check from the server, not typed by the user: yes?", 2),
  ]);
  expect(items[0]).toMatchObject({ role: "server" });
  expect(items[1]).toMatchObject({ role: "user" });
});
