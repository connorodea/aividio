import { expect, test, type Page } from "@playwright/test";

// Schedules through the real API and dashboard. E2E_AGENT=on: API from e2e/agent_fake_model.py, plus a real worker with
// VS_AGENT_CONTINUOUS_MIN_DELAY_SECONDS=60 and a scripted model (the past-runs step waits for one occurrence).
const apiKey = process.env.E2E_API_KEY ?? "";
const agent = process.env.E2E_AGENT;
test.skip(!apiKey || !agent, "set E2E_API_KEY and E2E_AGENT=on|off to run");

async function logIn(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

// E2E_AGENT=off: a tenant with one active schedule named "Left on", on an API whose agent is off.
test("while the agent is off, a schedule can still be stopped but not started", async ({ page }) => {
  test.skip(!apiKey || agent !== "off", "set E2E_API_KEY and E2E_AGENT=off to run");
  await logIn(page);
  await page.goto("/agent/schedules");
  await expect(page.getByText("The agent is off")).toBeVisible();
  await expect(page.getByRole("button", { name: "Make schedule" })).toBeDisabled();
  const row = page.getByTestId("schedule-row").filter({ hasText: "Left on" });
  await row.getByRole("button", { name: "Pause" }).click();
  await expect(row.getByTestId("schedule-status")).toHaveText("paused");
  await expect(row.getByRole("button", { name: "Resume" })).toBeDisabled();
  await row.getByRole("button", { name: "Cancel schedule" }).click();
  await row.getByRole("button", { name: "Yes, stop for good" }).click();
  await expect(row.getByTestId("schedule-status")).toHaveText("cancelled");
});

test("make, pause, resume and cancel schedules, and read a past run", async ({ page }) => {
  test.skip(!apiKey || agent !== "on", "set E2E_API_KEY and E2E_AGENT=on to run");
  test.setTimeout(300_000);
  await logIn(page);

  await page.goto("/agent");
  await page.getByRole("link", { name: "Schedules" }).click();
  await page.waitForURL("**/agent/schedules");
  await expect(page.getByText("No schedules yet.")).toBeVisible();

  // The form's own check, then the server's own refusal, both shown to the user.
  const save = page.getByRole("button", { name: "Make schedule" });
  await save.click();
  await expect(page.getByText("Give the schedule a name.")).toBeVisible();
  await page.getByLabel("Name").fill("Monday tides");
  await page.getByLabel("What the agent should do each time").fill("Say hello");
  await page.getByLabel("Cron line").fill("* * * * *");
  await save.click();
  await expect(page.getByRole("alert").filter({ hasText: "Not saved" })).toContainText(/at most|often/);

  await page.getByLabel("Cron line").fill("0 9 * * 1");
  await expect(page.getByLabel("Time zone")).not.toHaveValue("");
  await page.getByLabel("Time zone").fill("America/Denver");
  await save.click();
  const cron = page.getByTestId("schedule-row").filter({ hasText: "Monday tides" });
  await expect(cron.getByTestId("schedule-status")).toHaveText("active");
  await expect(cron.getByTestId("schedule-timing")).toHaveText("0 9 * * 1 (America/Denver)");
  await expect(cron.getByTestId("schedule-next")).toContainText(/M[DS]T/);
  await expect(page.getByLabel("Name")).toHaveValue("");

  // It was saved by the server: a new load shows it.
  await page.reload();
  await cron.getByRole("button", { name: "Pause" }).click();
  await expect(cron.getByTestId("schedule-status")).toHaveText("paused");
  await expect(cron.getByTestId("schedule-next")).toHaveCount(0);
  await cron.getByRole("button", { name: "Resume" }).click();
  await expect(cron.getByTestId("schedule-status")).toHaveText("active");
  await cron.getByRole("button", { name: "Cancel schedule" }).click();
  await cron.getByRole("button", { name: "Keep it" }).click();
  await expect(cron.getByTestId("schedule-status")).toHaveText("active");
  await cron.getByRole("button", { name: "Cancel schedule" }).click();
  await cron.getByRole("button", { name: "Yes, stop for good" }).click();
  await expect(cron.getByTestId("schedule-status")).toHaveText("cancelled");
  await expect(cron.getByRole("button", { name: "Resume" })).toHaveCount(0);
  await cron.getByText("Past runs").click();
  await expect(cron.getByText("No runs yet.")).toBeVisible();

  // Continuous: the worker runs it, and its run shows here with a way to the conversation.
  await page.getByLabel("Name").fill("Hello loop");
  await page.getByLabel("What the agent should do each time").fill("Say hello");
  await page.getByLabel("Again and again").check();
  await page.getByLabel("Minutes between runs").fill("1");
  await page.getByLabel("Number of runs").fill("1");
  await save.click();
  const loop = page.getByTestId("schedule-row").filter({ hasText: "Hello loop" });
  await expect(loop.getByTestId("schedule-timing")).toContainText("0 of 1 runs done");
  const occurrence = loop.getByTestId("schedule-occurrence");
  await expect(async () => {
    await page.reload();
    await loop.getByText("Past runs").click();
    await expect(occurrence.first()).toContainText("succeeded", { timeout: 3_000 });
    await expect(loop.getByTestId("schedule-status")).toHaveText("finished", { timeout: 3_000 });
    await expect(loop.getByTestId("schedule-timing")).toContainText("1 of 1 runs done", { timeout: 3_000 });
  }).toPass({ timeout: 180_000, intervals: [5_000] });
  await occurrence.first().getByRole("link", { name: "Conversation" }).click();
  await page.waitForURL(/\/agent\?c=[0-9a-f-]{36}$/);
  await expect(page.getByTestId("agent-tool")).toHaveCount(0);
  await expect(page.getByText("Say hello").first()).toBeVisible();
});
