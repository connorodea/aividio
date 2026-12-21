import { expect, test } from "@playwright/test";

// Notes through the real API, with a scripted model (e2e/agent_fake_model.py). Needs E2E_AGENT=on.
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey || process.env.E2E_AGENT !== "on", "set E2E_API_KEY and E2E_AGENT=on to run this");

test("the user and the agent keep notes, and a deleted note stays deleted", async ({ page }) => {
  test.setTimeout(240_000);
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
  await page.goto("/agent");
  const notes = page.getByTestId("agent-note");
  await expect(page.getByTestId("agent-memory")).toContainText("No notes yet.");

  await page.getByLabel("New note").fill("Keep videos under 30 seconds");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  // The first request compiles the route on a dev server, which takes longer than the default wait.
  await expect(notes).toHaveCount(1, { timeout: 120_000 });
  await expect(notes.first()).toContainText("Added by you");

  // A note is plain text here too.
  await page.getByLabel("New note").fill('<img src=x onerror="window.__noteInjected=true">');
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(notes).toHaveCount(2);
  expect(await page.evaluate(() => (window as unknown as { __noteInjected?: boolean }).__noteInjected)).toBeUndefined();

  const refused = "my key is vs_abcdefghijklmnop";
  await page.getByLabel("New note").fill(refused);
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByTestId("agent-memory-problem")).toContainText("key, token");
  await expect(notes).toHaveCount(2);
  await page.getByLabel("New note").fill("");

  const box = page.getByLabel("Message");
  await box.fill("Please remember this");
  await box.press("Enter");
  await page.waitForURL((url) => url.searchParams.has("c"));
  await expect(page.getByTestId("agent-action").first()).toContainText("remember: ok");

  await page.reload();
  await expect(notes).toHaveCount(3);
  await expect(notes.nth(2)).toContainText("Prefer a calm voice");
  await expect(notes.nth(2)).toContainText("Added by the agent");
  await page.screenshot({ path: process.env.E2E_SHOT ?? "/tmp/agent-memory.png", fullPage: true });

  await page.getByRole("button", { name: "Delete note: Prefer a calm voice" }).click();
  await expect(notes).toHaveCount(2);
  await page.reload();
  await expect(notes).toHaveCount(2);
  await expect(page.getByTestId("agent-memory")).not.toContainText("Prefer a calm voice");
});
