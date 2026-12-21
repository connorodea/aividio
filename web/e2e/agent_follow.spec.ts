import { expect, test, type Page } from "@playwright/test";

// Following, stopping and steering a run through the real API, with a scripted model (e2e/agent_fake_model.py).
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey || process.env.E2E_AGENT !== "on", "set E2E_API_KEY and E2E_AGENT=on to run this");

async function start(page: Page, words: string) {
  await page.goto("/agent");
  const box = page.getByLabel("Message");
  await box.fill(words);
  await box.press("Enter");
  await page.waitForURL((url) => url.searchParams.has("c"));
  await expect(page.getByTestId("agent-running")).toBeVisible();
}

test.beforeEach(async ({ page }) => {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
});

test("a run shows its steps as they happen, also after a reload, and Stop ends it", async ({ page }) => {
  test.setTimeout(240_000);
  await start(page, "Check my jobs slowly");
  await expect(page.getByTestId("agent-step").filter({ hasText: "list_jobs finished" }).first()).toBeVisible({ timeout: 30_000 });

  await page.reload();
  await expect(page.getByTestId("agent-running")).toBeVisible();
  await expect(page.getByTestId("agent-step").first()).toBeVisible();
  const toolsBefore = await page.getByTestId("agent-tool").count();
  expect(toolsBefore).toBeGreaterThan(0);

  await page.getByRole("button", { name: "Stop" }).click();
  await expect(page.getByTestId("agent-running")).toHaveCount(0, { timeout: 30_000 });
  await expect(page.getByTestId("agent-run").first()).toContainText("stopped");
  await expect(page.getByTestId("agent-run").first()).toContainText("interrupted");
  await expect(page.getByRole("button", { name: "Send" })).toBeVisible();

  // Nothing runs after the stop.
  const events = await (await page.request.get(`/api/agent/conversations/${new URL(page.url()).searchParams.get("c")}/events`)).json();
  const last = events[events.length - 1];
  expect(last.kind).toBe("run_finished");
  await page.waitForTimeout(4_000);
  const later = await (await page.request.get(`/api/agent/conversations/${new URL(page.url()).searchParams.get("c")}/events`)).json();
  expect(later).toHaveLength(events.length);
});

test("words added during a run show as unread, reach the model, and change what it does", async ({ page }) => {
  test.setTimeout(240_000);
  await start(page, "Check my jobs slowly");
  await expect(page.getByRole("button", { name: "Add to run" })).toBeVisible();
  const box = page.getByLabel("Message");
  await box.fill("That is enough, please finish");
  await box.press("Enter");
  await expect(box).toHaveValue("");
  await expect(page.getByTestId("agent-unread")).toContainText("That is enough");

  await expect(page.getByTestId("agent-running")).toHaveCount(0, { timeout: 60_000 });
  await expect(page.getByTestId("agent-assistant").last()).toContainText("Understood, I read what you added.");
  await expect(page.getByTestId("agent-user").last()).toContainText("That is enough, please finish");
  await expect(page.getByTestId("agent-unread")).toHaveCount(0);
  await expect(page.getByTestId("agent-run").first()).toContainText("succeeded");
  await page.screenshot({ path: process.env.E2E_SHOT ?? "/tmp/agent-follow.png", fullPage: true });
});
