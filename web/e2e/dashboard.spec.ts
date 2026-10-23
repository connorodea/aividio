import { expect, test, type Page } from "@playwright/test";

const apiKey = process.env.E2E_API_KEY ?? "";

test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");

// Renders take ~20-40 s locally but 4-7 min on the production server (CAX21 + Kokoro); override for live runs.
const RENDER_TIMEOUT_MS = Number(process.env.E2E_RENDER_TIMEOUT_MS ?? 300_000);

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

async function createJob(page: Page, topic: string) {
  await page.getByLabel("New job topic (3-500 characters)").fill(topic);
  await page.getByRole("button", { name: "Create job" }).click();
}

// No axe dependency: verify label association directly in the DOM.
async function expectFormControlsLabelled(page: Page) {
  const unlabelled = await page.evaluate(() =>
    Array.from(
      document.querySelectorAll<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>(
        "input, textarea, select",
      ),
    )
      .filter(
        (el) =>
          !(el.labels?.length ?? 0) &&
          !el.hasAttribute("aria-label") &&
          !el.hasAttribute("aria-labelledby"),
      )
      .map((el) => el.id || el.getAttribute("name") || el.type),
  );
  expect(unlabelled, "form controls without an associated label").toEqual([]);
}

test("redirects to /login when logged out", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/login/);
  await expect(page.getByRole("heading", { name: "Log in with an API key" })).toBeVisible();
});

test("wrong API key shows the alert 'API key not recognised'", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("API key").fill(`e2e-invalid-${crypto.randomUUID()}`);
  await page.getByRole("button", { name: "Log in" }).click();
  // Next.js also renders an empty role="alert" route announcer, so match by text.
  await expect(page.getByRole("alert").filter({ hasText: "API key not recognised" })).toBeVisible();
});

test("login lands on the dashboard with the Jobs heading", async ({ page }) => {
  await login(page);
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Jobs" })).toBeVisible();
});

test("a created job completes and serves its artifacts", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000); // render can queue behind other jobs on a busy worker
  const topic = `e2e ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);

  const row = page.getByRole("row").filter({ hasText: topic });
  await expect(row).toBeVisible();
  await row.getByRole("link", { name: "View" }).click();

  await expect(page).toHaveURL(/\/jobs\//);
  await expect(page.getByRole("heading", { name: topic })).toBeVisible();

  // .first(): the badge may not be the only exact "succeeded" text node (live stage line).
  // The download links render only once the job has succeeded.
  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });

  // <video> has no implicit ARIA role, so a tag selector is unavoidable here.
  const video = page.locator("video");
  await expect(video).toBeVisible({ timeout: 30_000 });
  await expect
    .poll(() => video.evaluate((el) => (el as HTMLVideoElement).readyState), { timeout: 30_000 })
    .toBeGreaterThanOrEqual(1);
  expect(await video.evaluate((el) => (el as HTMLVideoElement).videoWidth)).toBe(1080);
  expect(await video.evaluate((el) => (el as HTMLVideoElement).videoHeight)).toBe(1920);

  const captionsHref = await page.getByRole("link", { name: "captions.srt" }).getAttribute("href");
  if (!captionsHref) throw new Error("captions.srt link has no href");
  const captions = await page.request.get(new URL(captionsHref, page.url()).toString());
  expect(captions.status(), "captions.srt link should respond 200").toBe(200);
  expect((await captions.text()).trim().length, "captions.srt body").toBeGreaterThan(0);
});

test("logout returns to /login and closes the session", async ({ page }) => {
  await login(page);
  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page).toHaveURL(/\/login/);
  await page.goto("/");
  await expect(page).toHaveURL(/\/login/);
});

test("inputs are labelled and progress is announced as a progressbar", async ({ page }) => {
  await page.goto("/login");
  await expectFormControlsLabelled(page);

  await login(page);
  await expectFormControlsLabelled(page);

  const topic = `e2e a11y ${crypto.randomUUID()}`;
  await createJob(page, topic);
  await expect(page.getByRole("row").filter({ hasText: topic })).toBeVisible();

  const progress = page.getByRole("progressbar").first();
  await expect(progress).toBeVisible();
  await expect(progress).toHaveAttribute("aria-valuenow", /^\d+$/);
  await expect(progress).toHaveAttribute("aria-valuemin", "0");
  await expect(progress).toHaveAttribute("aria-valuemax", "100");
});

test("template picker sends the chosen template", async ({ page }) => {
  await login(page);
  const select = page.getByLabel("Template");
  await expect(select.locator("option")).toHaveCount(4);
  await select.selectOption("karaoke");
  await expect(page.getByText("Word-by-word emphasis", { exact: false })).toBeVisible();
  const topic = `e2e template ${crypto.randomUUID()}`;
  await createJob(page, topic);
  await expect(page.getByRole("row").filter({ hasText: topic })).toBeVisible();
  const jobs = await (await page.request.get("/api/jobs")).json();
  expect(jobs.find((j: { topic: string }) => j.topic === topic)?.template).toBe("karaoke");
});

test("editing a caption re-renders a new video", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000);
  const topic = `e2e edit ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);
  await page.getByRole("row").filter({ hasText: topic }).getByRole("link", { name: "View" }).click();
  // The download links render only once the job has succeeded.
  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const first = page.getByLabel("Caption 1", { exact: true });
  await expect(first).toBeVisible({ timeout: 30_000 });
  await first.fill("EDITED FIRST CAPTION");
  const parentPath = new URL(page.url()).pathname;
  await page.getByRole("button", { name: "Re-render with edits" }).click();
  // The edit creates a child job; wait for its page before reading its download links.
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/") && url.pathname !== parentPath, { timeout: 30_000 });
  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const href = await page.getByRole("link", { name: "captions.srt" }).getAttribute("href");
  const srt = await (await page.request.get(new URL(href!, page.url()).toString())).text();
  expect(srt).toContain("EDITED FIRST CAPTION");
});

test("export square from the job page renders a 1080x1080 video", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000);
  const topic = `e2e export ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);
  await page.getByRole("row").filter({ hasText: topic }).getByRole("link", { name: "View" }).click();
  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const parentPath = new URL(page.url()).pathname;
  await page.getByRole("button", { name: /Export square/ }).click();
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/") && url.pathname !== parentPath, { timeout: 30_000 });
  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const video = page.locator("video");
  await expect.poll(() => video.evaluate((el) => (el as HTMLVideoElement).readyState), { timeout: 30_000 })
    .toBeGreaterThanOrEqual(1);
  expect(await video.evaluate((el) => [(el as HTMLVideoElement).videoWidth, (el as HTMLVideoElement).videoHeight]))
    .toEqual([1080, 1080]);
});

test("stats page shows usage", async ({ page }) => {
  await login(page);
  await page.getByRole("link", { name: "Stats" }).click();
  await expect(page).toHaveURL(/\/stats/);
  await expect(page.getByText(/success rate/i).first()).toBeVisible();
  await expect(page.getByRole("table").first()).toBeVisible();
  await expect(page.getByRole("heading", { name: "Recommended template" })).toBeVisible();
});

test("form preselects and labels the recommended template", async ({ page }) => {
  await page.route("**/api/recommendations", (route) =>
    route.fulfill({ json: { template: "calm", confidence: "low", reason: null, scores: {} } }),
  );
  await login(page);
  const picker = page.getByLabel("Template");
  await expect(picker).toHaveValue("calm");
  await expect(picker.locator("option[value=calm]")).toHaveText(/\(recommended\)/);
  await expect(page.getByText("Recommended from your A/B tests (confidence: low)")).toBeVisible();
  await picker.selectOption("bold");
  await expect(picker).toHaveValue("bold");
  await expect(picker.locator("option[value=calm]")).toHaveText(/\(recommended\)/);
});

test("delete from server needs the download confirmation, then removes the files", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000);
  const topic = `purge ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);
  await page.getByRole("row").filter({ hasText: topic }).getByRole("link", { name: "View" }).click();
  await expect(page.getByRole("link", { name: "Download video (MP4)" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const button = page.getByRole("button", { name: "Delete video from server" });
  await expect(button).toBeDisabled();
  await page.getByLabel("I have downloaded and saved this video").check();
  await button.click();
  await expect(page.getByText(/deleted from the server on/)).toBeVisible();
  await expect(page.getByRole("link", { name: "Download video (MP4)" })).toHaveCount(0);
  const id = page.url().split("/jobs/")[1];
  const files = await page.request.get(`/api/jobs/${id}/files`);
  expect(files.status(), "files after purge").toBe(410);
});
