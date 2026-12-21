import { expect, test, type Page } from "@playwright/test";

const apiKey = process.env.E2E_API_KEY ?? "";

test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");

// Renders take ~20-40 s locally but 4-7 min on the production server (CAX21 + Kokoro); override for live runs.
const RENDER_TIMEOUT_MS = Number(process.env.E2E_RENDER_TIMEOUT_MS ?? 300_000);

async function login(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

// Generating a video opens its job page.
async function createJob(page: Page, topic: string) {
  await page.getByLabel("What's your video about?").fill(topic);
  await page.getByRole("button", { name: "Generate video" }).click();
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/"));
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
  await expect(page.getByRole("heading", { name: "Sign in to AIVIDIO" })).toBeVisible();
});

test("wrong API key shows the alert 'API key not recognised'", async ({ page }) => {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(`e2e-invalid-${crypto.randomUUID()}`);
  await page.getByRole("button", { name: "Log in" }).click();
  // Next.js also renders an empty role="alert" route announcer, so match by text.
  await expect(page.getByRole("alert").filter({ hasText: "API key not recognised" })).toBeVisible();
});

test("login lands on the dashboard with the recent jobs heading", async ({ page }) => {
  await login(page);
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Recent jobs", exact: true })).toBeVisible();
});

test("a created job completes and serves its artifacts", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000); // render can queue behind other jobs on a busy worker
  const topic = `e2e ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);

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
  await expect(page.getByRole("heading", { name: topic })).toBeVisible();

  const progress = page.getByRole("progressbar").first();
  await expect(progress).toBeVisible();
  await expect(progress).toHaveAttribute("aria-valuenow", /^\d+$/);
  await expect(progress).toHaveAttribute("aria-valuemin", "0");
  await expect(progress).toHaveAttribute("aria-valuemax", "100");
});

test("template picker sends the chosen template", async ({ page }) => {
  await login(page);
  const looks = page.getByRole("group", { name: "Choose a look" }).getByRole("radio");
  await expect(looks).toHaveCount(7);
  await page.getByTestId("template-karaoke").click();
  await expect(page.getByRole("radio", { name: "Karaoke", exact: true })).toBeChecked();
  await expect(page.getByTestId("template-karaoke").getByText("Word-by-word emphasis", { exact: false })).toBeVisible();
  const topic = `e2e template ${crypto.randomUUID()}`;
  await createJob(page, topic);
  await expect(page.getByRole("heading", { name: topic })).toBeVisible();
  const jobs = await (await page.request.get("/api/jobs")).json();
  expect(jobs.find((j: { topic: string }) => j.topic === topic)?.template).toBe("karaoke");
});

test("editing a caption re-renders a new video", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000);
  const topic = `e2e edit ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);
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
  test.setTimeout(RENDER_TIMEOUT_MS + 120_000);
  await login(page);
  await createJob(page, `e2e stats ${crypto.randomUUID()}`);
  await expect(page.getByRole("link", { name: "Download MP4" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  await page.getByRole("complementary", { name: "Main" }).getByRole("link", { name: "Stats", exact: true }).click();
  await expect(page).toHaveURL(/\/stats/);
  await expect(page.getByRole("heading", { name: "Success rate", exact: true })).toBeVisible();
  await expect(page.getByRole("table", { name: "Videos and success rate per template" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Recommended template" })).toBeVisible();
});

test("form preselects and labels the recommended template", async ({ page }) => {
  await page.route("**/api/recommendations", (route) =>
    route.fulfill({ json: { template: "calm", confidence: "low", reason: null, scores: {} } }),
  );
  await login(page);
  const calm = page.getByRole("radio", { name: "Calm", exact: true });
  await expect(calm).toBeChecked();
  await expect(page.getByTestId("template-calm").getByText("Recommended", { exact: true })).toBeVisible();
  await expect(page.getByText("Recommended from your A/B tests (confidence: low)")).toBeVisible();
  await page.getByTestId("template-bold").click();
  await expect(page.getByRole("radio", { name: "Bold", exact: true })).toBeChecked();
  await expect(calm).not.toBeChecked();
  await expect(page.getByTestId("template-calm").getByText("Recommended", { exact: true })).toBeVisible();
});

test("delete from server needs the download confirmation, then removes the files", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000);
  const topic = `purge ${crypto.randomUUID()}`;
  await login(page);
  await createJob(page, topic);
  await expect(page.getByRole("link", { name: "Download MP4" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const button = page.getByRole("button", { name: "Delete video from server" });
  await expect(button).toBeDisabled();
  await page.getByLabel("I have downloaded and saved this video").check();
  await button.click();
  await expect(page.getByText(/deleted from the server on/)).toBeVisible();
  await expect(page.getByRole("link", { name: "Download MP4" })).toHaveCount(0);
  const id = page.url().split("/jobs/")[1];
  const files = await page.request.get(`/api/jobs/${id}/files`);
  expect(files.status(), "files after purge").toBe(410);
});

test("library shows a card grid that filters by status and opens a job", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 120_000);
  await login(page);
  await createJob(page, `e2e library ${crypto.randomUUID()}`);
  await expect(page.getByRole("link", { name: "Download MP4" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  await page.getByRole("complementary", { name: "Main" }).getByRole("link", { name: "Library", exact: true }).click();
  await expect(page).toHaveURL(/\/library$/);
  await expect(page.getByRole("heading", { name: "Library" })).toBeVisible();
  const cards = page.getByTestId("job-card");
  await expect(cards.first()).toBeVisible();
  await page.getByRole("button", { name: /^Ready/ }).click();
  await expect(page.getByRole("button", { name: /^Ready/ })).toHaveAttribute("aria-pressed", "true");
  const statuses = await cards.evaluateAll((els) => els.map((el) => el.getAttribute("data-status")));
  expect(statuses.length).toBeGreaterThan(0);
  expect(new Set(statuses)).toEqual(new Set(["succeeded"]));
  await cards.first().click();
  await expect(page).toHaveURL(/\/jobs\//);
});

test("settings masks the API key, reveals and copies it, and shows server health", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await login(page);
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(page).toHaveURL(/\/settings$/);
  const key = page.getByTestId("api-key");
  await expect(key).not.toHaveText(apiKey);
  await expect(key).toContainText("•");
  await page.getByRole("button", { name: "Show API key" }).click();
  await expect(key).toHaveText(apiKey);
  await page.getByRole("button", { name: "Copy key" }).click();
  await expect(page.getByTestId("toast").filter({ hasText: "API key copied" })).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(apiKey);
  await expect(page.getByTestId("server-status")).toHaveText(/Online/);
  await expect(page.getByTestId("server-version")).not.toHaveText("—");
  await page.getByRole("button", { name: "Log out of this browser" }).click();
  await expect(page).toHaveURL(/\/login/);
});

test("theme toggle switches to dark, persists across reloads, and settings can reset it", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "light" });
  await login(page);
  const html = page.locator("html");
  await expect(html).not.toHaveClass(/dark/);
  const toggle = page.getByRole("button", { name: /theme/i }).first();
  await toggle.click(); // system -> light
  await toggle.click(); // light -> dark
  await expect(html).toHaveClass(/dark/);
  await page.reload();
  await expect(html).toHaveClass(/dark/);
  await page.goto("/settings");
  await page.getByText("System", { exact: true }).click();
  await expect(html).not.toHaveClass(/dark/);
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(html).toHaveClass(/dark/);
});

test("mobile menu opens the sidebar as a drawer", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page);
  const nav = page.getByRole("complementary", { name: "Main" });
  await expect(nav).toBeHidden();
  await page.getByRole("button", { name: "Open menu" }).click();
  const drawer = page.getByRole("dialog", { name: "Main" });
  await expect(drawer).toBeVisible();
  await drawer.getByRole("link", { name: "Stats", exact: true }).click();
  await expect(page).toHaveURL(/\/stats/);
  await expect(nav).toBeHidden();
});

test("login help link explains API keys and leads back", async ({ page }) => {
  await page.goto("/login");
  await page.getByRole("navigation", { name: "Website" }).getByRole("link", { name: "Help", exact: true }).click();
  await expect(page).toHaveURL(/\/help$/);
  await expect(page.getByRole("heading", { name: "How API keys work" })).toBeVisible();
  await page.getByRole("link", { name: "Back to log in" }).click();
  await expect(page).toHaveURL(/\/login$/);
});

test("create form offers installed voices with a playable preview", async ({ page }) => {
  await login(page);
  await page.getByTestId("settings-tab-voice").click();
  const select = page.getByTestId("voice-select");
  await expect(select).toBeVisible();
  const options = await select.locator("option").allTextContents();
  test.skip(options.length < 2, "the server narrates with espeak, so no voices are listed");
  const voiceId = await select.locator("option").nth(1).getAttribute("value");
  await select.selectOption(voiceId!);
  const res = await page.request.get(`/api/voices/${voiceId}/preview`);
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toContain("audio/wav");
  expect((await res.body()).subarray(0, 4).toString()).toBe("RIFF");
  await expect(page.getByTestId("voice-preview")).toBeEnabled();
});

test("create form offers caption styles with preview stills", async ({ page }) => {
  await login(page);
  await page.getByTestId("settings-tab-captions").click();
  const neon = page.getByTestId("caption-style-neon");
  await expect(neon).toBeVisible();
  await expect(page.getByTestId("caption-style-template").locator("input")).toBeChecked();
  await expect(page.getByTestId("caption-font")).toBeDisabled();
  await neon.click();
  await expect(neon.locator("input")).toBeChecked();
  const img = await page.request.get("/caption-styles/neon.png");
  expect(img.status()).toBe(200);
  expect(img.headers()["content-type"]).toContain("image/png");
});

test("an unknown or malformed job link answers 404 on first load", async ({ page }) => {
  await login(page);
  for (const id of ["00000000-0000-4000-8000-000000000000", "not-a-job-id", "missing"]) {
    const res = await page.goto(`/jobs/${id}`);
    expect(res?.status()).toBe(404);
    expect(new URL(page.url()).pathname).toBe(`/jobs/${id}`);
    await expect(page.getByText("Video not found")).toBeVisible();
    await expect(page.getByRole("link", { name: "Open library", exact: true })).toHaveAttribute("href", "/library");
  }
});
