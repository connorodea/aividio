import { expect, test, type Page } from "@playwright/test";

// Chat, tool calls, grants and run history through the real API, with a scripted model (e2e/agent_fake_model.py).
// Run with E2E_AGENT=on against that server, or E2E_AGENT=off against an API whose agent is off.
const apiKey = process.env.E2E_API_KEY ?? "";
const mode = process.env.E2E_AGENT ?? "";
test.skip(!apiKey || !mode, "set E2E_API_KEY and E2E_AGENT=on|off to run the agent E2E suite");

async function login(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

test("off: the screen says so and cannot send", async ({ page }) => {
  test.skip(mode !== "off");
  await login(page);
  await page.getByRole("link", { name: "Agent", exact: true }).first().click();
  await page.waitForURL("**/agent");
  await expect(page.getByText("The agent is off")).toBeVisible();
  await expect(page.getByText(/\.\s+You can still read earlier conversations/)).toBeVisible();
  await expect(page.getByLabel("Message")).toBeDisabled();
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  const conversations = await (await page.request.get("/api/agent/conversations")).json();
  expect(conversations).toEqual([]);
});

test("on: chat makes a job, destructive tools wait for a grant, history shows it all", async ({ page }) => {
  test.skip(mode !== "on");
  test.setTimeout(240_000);
  await login(page);
  await page.goto("/agent");
  const before = await (await page.request.get("/api/jobs")).json();

  const box = page.getByLabel("Message");
  await box.fill("Please make a video about tides");
  await box.press("Enter");
  await page.waitForURL((url) => url.searchParams.has("c"));
  const id = new URL(page.url()).searchParams.get("c");
  await expect(page.getByTestId("agent-user").first()).toContainText("make a video about tides");
  await expect(page.getByTestId("agent-tool").first()).toContainText("create_job");
  await expect(page.getByRole("navigation", { name: "Conversations" })).toContainText("Please make a video");

  // Model text is data: the markup is shown, not run.
  await expect(page.getByTestId("agent-assistant").first()).toContainText("<img src=x onerror");
  expect(await page.evaluate(() => "__agentInjected" in window)).toBe(false);
  await expect(page.locator('[role="log"] img')).toHaveCount(0);

  const jobs = await (await page.request.get("/api/jobs")).json();
  expect(jobs).toHaveLength(before.length + 1);
  const jobId = jobs[0].id;

  await expect(page.getByTestId("agent-run")).toHaveCount(1);
  await expect(page.getByTestId("agent-run").first()).toContainText("succeeded");
  await expect(page.getByTestId("agent-action").first()).toContainText("create_job: ok");
  // Two scripted calls of 1000 tokens in and 100 out, at the default Haiku prices.
  await expect(page.getByTestId("agent-month-spend")).toContainText("$0.0003");

  // No grant: the tool is denied and the job stays alive.
  const allow = page.getByLabel("Allow cancel_job");
  await expect(allow).not.toBeChecked();
  await box.fill(`cancel ${jobId}`);
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByTestId("agent-run")).toHaveCount(2);
  await expect(page.getByTestId("agent-action").first()).toContainText("cancel_job: denied");
  expect((await (await page.request.get(`/api/jobs/${jobId}`)).json()).status).not.toBe("cancelled");

  // The grant is the user's click, kept across a reload.
  // The box shows what the server saved, so it changes only when the PUT returns.
  await allow.click();
  await expect(allow).toBeChecked();
  await page.reload();
  await expect(page.getByLabel("Allow cancel_job")).toBeChecked();
  await page.getByLabel("Message").fill(`cancel ${jobId}`);
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByTestId("agent-run")).toHaveCount(3);
  await expect(page.getByTestId("agent-action").first()).toContainText("cancel_job: ok");
  await expect.poll(async () => (await (await page.request.get(`/api/jobs/${jobId}`)).json()).status,
    { timeout: 120_000 }).toBe("cancelled");

  // Opening the conversation from a fresh page shows the same story.
  await page.goto(`/agent?c=${id}`);
  await expect(page.getByTestId("agent-run")).toHaveCount(3);

  // The proxy refuses anything but the agent's own routes.
  expect((await page.request.get("/api/agent/conversations/..%2F..%2Faccount")).status()).toBe(404);
  expect((await page.request.delete(`/api/agent/conversations/${id}`)).status()).toBe(404);
});
