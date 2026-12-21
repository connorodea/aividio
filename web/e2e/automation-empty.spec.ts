import { expect, test } from "@playwright/test";

const apiKey = process.env.E2E_API_KEY ?? "";

test("the empty automation state leads to the schedule form", async ({ page }) => {
  test.skip(!apiKey, "Set E2E_API_KEY for a tenant with no agent schedules");
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
  await page.goto("/agent/schedules");
  await expect(page.getByRole("heading", { name: "Automations" })).toBeVisible();
  test.skip((await page.getByTestId("schedule-row").count()) > 0, "Tenant already has agent schedules");
  await expect(page.getByText("No schedules yet.")).toBeVisible();
  await page.getByRole("link", { name: "Create schedule" }).click();
  await expect(page.getByLabel("Name", { exact: true })).toBeFocused();
});
