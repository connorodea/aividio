import { expect, test } from "@playwright/test";

// Permission modes through the real API, with a scripted model (e2e/agent_fake_model.py). Needs E2E_AGENT=on.
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey || process.env.E2E_AGENT !== "on", "set E2E_API_KEY and E2E_AGENT=on to run this");

test("always ask stops the video until the user answers, and no runs nothing", async ({ page }) => {
  test.setTimeout(240_000);
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
  await page.goto("/agent");
  const before = (await (await page.request.get("/api/jobs")).json()).length;

  // A conversation exists after the first message, and only then does its setting show.
  const box = page.getByLabel("Message");
  await box.fill("Hello");
  await box.press("Enter");
  await page.waitForURL((url) => url.searchParams.has("c"));
  await expect(page.getByTestId("agent-run")).toHaveCount(1);

  await page.getByText("When to ask you first").click();
  await page.getByLabel("create_job").selectOption("ask");
  await expect(page.getByLabel("create_job")).toBeEnabled();
  await page.reload();
  await expect(page.getByLabel("create_job")).toHaveValue("ask");

  await box.fill("Please make a video about tides");
  await page.getByRole("button", { name: "Send" }).click();
  const ask = page.getByTestId("agent-ask");
  await expect(ask).toContainText("create_job");
  await expect(ask).toContainText("How tides work");
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  expect((await (await page.request.get("/api/jobs")).json()).length).toBe(before);

  // The question is the server's, so it is still there after a reload.
  await page.reload();
  await expect(page.getByTestId("agent-ask")).toContainText("create_job");

  await page.getByRole("button", { name: "No", exact: true }).click();
  await expect(page.getByTestId("agent-ask")).toHaveCount(0);
  await expect(page.getByTestId("agent-action").first()).toContainText("create_job: declined");
  expect((await (await page.request.get("/api/jobs")).json()).length).toBe(before);

  await box.fill("Please make a video about tides");
  await page.getByRole("button", { name: "Send" }).click();
  await page.getByRole("button", { name: "Yes, run it" }).click();
  await expect(page.getByTestId("agent-ask")).toHaveCount(0);
  await expect(page.getByTestId("agent-action").first()).toContainText("create_job: ok");
  expect((await (await page.request.get("/api/jobs")).json()).length).toBe(before + 1);
  await page.screenshot({ path: process.env.E2E_SHOT ?? "/tmp/agent-permissions.png", fullPage: true });
});
