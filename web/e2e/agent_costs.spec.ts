import { expect, test } from "@playwright/test";

// The cost view and the trace, through the real API with a scripted model (e2e/agent_fake_model.py). E2E_AGENT=on.
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey || process.env.E2E_AGENT !== "on", "set E2E_API_KEY and E2E_AGENT=on to run");

test("costs and trace show what one message did, and match the API", async ({ page }) => {
  test.setTimeout(240_000);
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");

  await page.goto("/agent");
  const box = page.getByLabel("Message");
  await box.fill("Please make a video about tides");
  await box.press("Enter");
  await page.waitForURL((url) => url.searchParams.has("c"));
  await expect(page.getByTestId("agent-tool").first()).toContainText("create_job");
  const id = new URL(page.url()).searchParams.get("c");

  await page.getByRole("link", { name: "Trace" }).click();
  await page.waitForURL(`**/agent/trace?c=${id}`);
  const run = page.getByTestId("trace-run").first();
  await expect(run.getByTestId("trace-model-call")).toHaveCount(2);
  const tool = run.getByTestId("trace-tool-call");
  await expect(tool).toContainText("create_job");
  await expect(tool.getByRole("link", { name: /^Job:/ })).toHaveAttribute("href", /\/jobs\/[0-9a-f-]{36}$/);
  await tool.getByText("Result", { exact: true }).click();
  await expect(tool.locator("pre")).toContainText("untrusted_data");

  await page.goto("/agent");
  await page.getByRole("link", { name: "Costs" }).click();
  await page.waitForURL("**/agent/costs");
  const body = await (await page.request.get("/api/agent/costs")).json();
  expect(body.claude.model_calls).toBeGreaterThanOrEqual(2);
  await expect(page.getByTestId("costs-calls")).toHaveText(String(body.claude.model_calls));
  await expect(page.getByTestId("costs-estimated")).toHaveText("$0.00");
  await expect(page.getByTestId("costs-jobs")).toHaveText(`${body.provider.jobs_with_a_record} of ${body.provider.jobs}`);
  const provider = page.getByRole("region", { name: "Video providers" });
  await expect(provider.getByText("This is not a bill")).toBeVisible();

  await page.getByRole("link", { name: "Earlier month" }).click();
  await page.waitForURL(/month=\d{4}-\d{2}/);
  await expect(page.getByTestId("costs-calls")).toHaveText("0");
  await expect(page.getByRole("link", { name: "Later month" })).toBeVisible();

  await page.goto(`/agent/trace?c=00000000-0000-4000-8000-000000000000`);
  await expect(page.getByText("Conversation not found")).toBeVisible();
});
