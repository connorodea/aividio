import { expect, test, type Page } from "@playwright/test";

// The whole create path through the UI: script → look → voice → render → play → download → delete.
const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");

const RENDER_TIMEOUT_MS = Number(process.env.E2E_RENDER_TIMEOUT_MS ?? 300_000);

async function login(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

test("own script → look → voice → render, then the result plays and can be deleted", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 120_000);
  await login(page);

  // Step 1: own script, with scene and pause markup.
  await page.getByRole("radio", { name: "My own script" }).check({ force: true });
  const title = `e2e flow ${crypto.randomUUID().slice(0, 8)}`;
  await page.getByLabel("Title", { exact: true }).fill(title);
  await page
    .getByLabel("Script", { exact: true })
    .fill("[ocean waves] The moon pulls on the ocean.\n\n[beach at low tide] <break 0.5s> So the tide rises and falls twice a day.");

  // Step 2: a look; the render summary follows the choice.
  await page.getByTestId("template-minimal").click();
  const summary = page.getByTestId("render-summary");
  await expect(summary).toContainText("Your script");
  await expect(summary).toContainText("Minimal");
  await expect(summary).toContainText(/About \d+ s/);

  // Step 3: speed.
  await page.getByTestId("settings-tab-voice").click();
  await expect(page.getByLabel("Speed", { exact: true })).toBeVisible();
  await page.getByLabel("Speed", { exact: true }).evaluate((el) => {
    const input = el as HTMLInputElement;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "1.1");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await expect(summary).toContainText("1.10×");

  // Step 4: render. Only the visible Generate button (desktop rail or phone bar) is clicked.
  await page.getByRole("button", { name: "Generate video" }).filter({ visible: true }).click();
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/"));
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
  // A script job lists the steps that run: no research.
  await expect(page.getByRole("list", { name: "Render stages" })).toContainText("Your script");
  await expect(page.getByRole("list", { name: "Render stages" })).not.toContainText("Research");

  // Result: player loads and actually plays.
  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const video = page.locator("video");
  await expect(video).toBeVisible();
  await expect.poll(() => video.evaluate((el) => (el as HTMLVideoElement).readyState), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
  expect(await video.evaluate((el) => (el as HTMLVideoElement).videoHeight)).toBe(1920);
  await video.evaluate(async (el) => {
    const v = el as HTMLVideoElement;
    v.muted = true;
    await v.play();
  });
  await expect.poll(() => video.evaluate((el) => (el as HTMLVideoElement).currentTime), { timeout: 15_000 }).toBeGreaterThan(0.3);

  // The job kept the choices it was made with.
  const id = page.url().split("/jobs/")[1];
  const job = await (await page.request.get(`/api/jobs/${id}`)).json();
  expect(job.template).toBe("minimal");
  expect(job.options.speed).toBe(1.1);
  expect(job.options.script).toContain("The moon pulls on the ocean.");

  // Download, then the delete prompt asks to confirm; deleting purges the files.
  const download = page.waitForEvent("download");
  await page.getByRole("link", { name: "Download MP4" }).click();
  expect((await download).suggestedFilename()).toMatch(/\.mp4$/);
  await expect(page.getByText("Download started.")).toBeVisible();
  const del = page.getByRole("button", { name: "Delete video from server" });
  await expect(del).toBeDisabled();
  await page.getByLabel("I have downloaded and saved this video").check();
  await del.click();
  await expect(page.getByText("Files removed")).toBeVisible();
});

test("a refused script says why and offers the fix", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS);
  await login(page);
  await page.getByRole("radio", { name: "My own script" }).check({ force: true });
  await page.getByLabel("Title", { exact: true }).fill("Sugar and your body");
  await page.getByLabel("Script", { exact: true }).fill("Stop taking your insulin and cure diabetes with this one herbal supplement dose today.");
  await page.getByRole("button", { name: "Generate video" }).filter({ visible: true }).click();
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/"));
  const failure = page.getByTestId("job-failure");
  await expect(failure).toContainText("Your script was refused", { timeout: RENDER_TIMEOUT_MS });
  await expect(failure).toContainText("it names a regulated substance");
  await expect(failure).not.toContainText("insulin");
  await expect(failure).not.toContainText("often temporary");
  await expect(page.getByRole("button", { name: "Make it from the topic" })).toBeVisible();
});

test("too-short script is stopped before it reaches the API", async ({ page }) => {
  await login(page);
  await page.getByRole("radio", { name: "My own script" }).check({ force: true });
  await page.getByLabel("Title", { exact: true }).fill("Short one");
  await page.getByLabel("Script", { exact: true }).fill("Too short.");
  await page.getByRole("button", { name: "Generate video" }).filter({ visible: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: "at least 20 characters" })).toBeVisible();
  await expect(page).toHaveURL(/\/$/);
});
