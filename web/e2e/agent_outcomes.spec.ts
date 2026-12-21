import { expect, test, type Page } from "@playwright/test";

// Video checks through the real API, a real worker and real renders, with a scripted model. E2E_AGENT=on: API and worker
// from e2e/agent_fake_model.py, with VS_AGENT_OUTCOME_MAX_REVISIONS=1 and a fresh tenant.
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey || process.env.E2E_AGENT !== "on", "set E2E_API_KEY and E2E_AGENT=on to run this");

async function ask(page: Page, words: string) {
  await page.goto("/agent");
  const box = page.getByLabel("Message");
  await box.fill(words);
  await box.press("Enter");
  await page.waitForURL((url) => url.searchParams.has("c"));
  await expect(page.getByTestId("agent-outcome")).toHaveCount(1, { timeout: 60_000 });
}

test.beforeEach(async ({ page }) => {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
});

test("a good video passes on the screen with no reload", async ({ page }) => {
  test.setTimeout(420_000);
  await ask(page, "Make a video and check it");
  const status = page.getByTestId("agent-outcome-status");
  await expect(status).toHaveText("Waiting for the video to finish");
  await expect(status).toHaveText("Passed every check", { timeout: 360_000 });
  const pass = page.getByTestId("agent-outcome-pass");
  await expect(pass).toHaveCount(1);
  await expect(pass).toContainText("100%");
  await expect(pass).toContainText("pass shape");
  await expect(page.getByRole("button", { name: "Stop checking" })).toHaveCount(0);
  await expect(page.getByTestId("agent-server")).toHaveCount(0);
});

test("a video that fails goes back once, then closes with both results and no chat bubble from the user", async ({ page }) => {
  test.setTimeout(720_000);
  await ask(page, "Make a video and check impossible");
  const status = page.getByTestId("agent-outcome-status");
  await expect(status).toHaveText("Did not pass", { timeout: 660_000 });
  const passes = page.getByTestId("agent-outcome-pass");
  await expect(passes).toHaveCount(2);
  await expect(passes.first()).toContainText("FAIL must_mention");
  await expect(page.getByTestId("agent-outcome")).toContainText("1 of 1 revisions");
  await expect(page.getByTestId("agent-outcome")).toContainText("must say: xyzzy plugh");
  await expect(page.getByTestId("agent-server")).toHaveCount(1);
  await expect(page.getByTestId("agent-user").filter({ hasText: "Automatic check" })).toHaveCount(0);
  await page.screenshot({ path: process.env.E2E_SHOT ?? "/tmp/agent-outcomes.png", fullPage: true });

  await passes.first().getByRole("link", { name: "Open video" }).click();
  await page.waitForURL("**/jobs/**");
  await expect(page.getByText("This page could not be found")).toHaveCount(0);
});

test("Stop checking closes an open check, after a reload too", async ({ page }) => {
  test.setTimeout(240_000);
  await ask(page, "Make a video and check impossible");
  await page.getByRole("button", { name: "Stop checking" }).click();
  const status = page.getByTestId("agent-outcome-status");
  await expect(status).toHaveText("Cancelled");
  await expect(page.getByTestId("agent-outcome")).toContainText("the user cancelled it");
  await page.reload();
  await expect(status).toHaveText("Cancelled");
  await expect(page.getByRole("button", { name: "Stop checking" })).toHaveCount(0);
});
