import { expect, test } from "@playwright/test";
import {
  chatItems,
  errorText,
  formatUsd,
  isAllowedAgentPath,
  runProblem,
  shiftMonth,
  titleFrom,
  type AgentMessage,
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
