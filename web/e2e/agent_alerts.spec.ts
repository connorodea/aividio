import { expect, test } from "@playwright/test";

// A schedule the server stopped, through the real API and a real worker. Run with E2E_API_KEY and E2E_ALERT set to the
// schedule name, after that schedule finished (agent-runs e2e script or any stopped schedule).
const apiKey = process.env.E2E_API_KEY ?? "";
const name = process.env.E2E_ALERT ?? "";
test.skip(!apiKey || !name, "set E2E_API_KEY and E2E_ALERT to run");

test("an alert shows on the agent screen and stays gone once read", async ({ page }) => {
  test.setTimeout(240_000);
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
  await page.goto("/agent");
  const alerts = page.getByTestId("agent-alerts");
  await expect(alerts.getByText(`Schedule “${name}” stopped`)).toBeVisible();
  await alerts.getByRole("button", { name: "Mark read" }).first().click();
  await expect(alerts.getByText(`Schedule “${name}” stopped`)).toHaveCount(0);
  await page.reload();
  await expect(page.getByText(`Schedule “${name}” stopped`)).toHaveCount(0);
});
