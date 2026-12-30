import { expect, test } from "@playwright/test";

// Topic → drafted script → edit → render: the video narrates the edited words and quota is charged only at render.
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");

const EDITED = "The moon pulls the sea toward it.\n\nThat bulge of water is the tide you see.";

test("write a draft, edit it, render it", async ({ page }) => {
  test.setTimeout(300_000);
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");

  const before = await (await page.request.get("/api/jobs")).json();
  await page.getByLabel("What's your video about?").fill("How tides work");
  await page.getByTestId("script-style").selectOption("how-to");
  await page.getByTestId("write-draft").click();

  await expect(page.getByTestId("draft-notice")).toBeVisible();
  const script = page.getByLabel("Script", { exact: true });
  await expect(script).toHaveValue(/step by step/);
  expect(await (await page.request.get("/api/jobs")).json()).toHaveLength(before.length);
  await expect(page.getByTestId("render-summary")).toContainText("Drafted script");

  await script.fill(EDITED);
  await page.getByRole("button", { name: "Generate video" }).filter({ visible: true }).click();
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/"));
  const id = new URL(page.url()).pathname.split("/").pop();
  const job = await (await page.request.get(`/api/jobs/${id}`)).json();
  expect(job.options.script).toBe(EDITED);
});
