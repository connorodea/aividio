import { execFileSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, test, type Page } from "@playwright/test";

const apiKey = process.env.E2E_API_KEY ?? "";
const RENDER_TIMEOUT_MS = Number(process.env.E2E_RENDER_TIMEOUT_MS ?? 300_000);

test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");

/** A real talking-head clip from E2E_UPLOAD_FILE, or a generated 6 s test pattern with a tone and a pause. */
function sourceVideo(): string {
  if (process.env.E2E_UPLOAD_FILE) return process.env.E2E_UPLOAD_FILE;
  const out = join(mkdtempSync(join(tmpdir(), "vs-e2e-")), "e2e_clip.mp4");
  execFileSync("ffmpeg", [
    "-v", "error", "-y",
    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=6",
    "-f", "lavfi", "-i", "aevalsrc='if(between(t,2,3.5),0,0.4*sin(2*PI*330*t))':s=48000:d=6",
    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", out,
  ]); // prettier-ignore
  return out;
}

async function login(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

async function openUploadTab(page: Page) {
  await page.getByRole("tab", { name: "Caption my video" }).click();
  await expect(page.getByRole("tab", { name: "Caption my video" })).toHaveAttribute("aria-selected", "true");
}

test("the topic form is still the default tab", async ({ page }) => {
  await login(page);
  await expect(page.getByRole("tab", { name: "Generate a video" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByLabel("What's your video about?")).toBeVisible();
});

test("upload tab shows plan limits, styles with previews and labelled controls", async ({ page }) => {
  await login(page);
  await openUploadTab(page);
  await expect(page.getByTestId("upload-limits")).toContainText(/MB|GB/);
  await expect(page.getByTestId("upload-limits")).toContainText(/long/);
  const styles = page.getByRole("group", { name: "Caption style" }).getByRole("radio");
  expect(await styles.count()).toBeGreaterThanOrEqual(4);
  for (const img of await page.locator('img[src^="/caption-styles/"]').all()) {
    await expect.poll(() => img.evaluate((el) => (el as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
  }
  await expect(page.getByRole("button", { name: "Make my short" })).toBeDisabled();
  const unlabelled = await page.evaluate(() =>
    Array.from(document.querySelectorAll<HTMLInputElement>("input, textarea, select"))
      .filter((el) => !(el.labels?.length ?? 0) && !el.hasAttribute("aria-label") && !el.hasAttribute("aria-labelledby"))
      .map((el) => el.id || el.name || el.type),
  );
  expect(unlabelled).toEqual([]);
});

test("a file that is not a video is refused with a reason", async ({ page }) => {
  await login(page);
  await openUploadTab(page);
  const fake = join(mkdtempSync(join(tmpdir(), "vs-e2e-")), "notes.mp4");
  writeFileSync(fake, "#EXTM3U\nhttp://169.254.169.254/latest/meta-data\n");
  await page.getByLabel("Video file").setInputFiles(fake);
  await expect(page.getByRole("alert").filter({ hasText: "Video not accepted" })).toBeVisible({ timeout: 60_000 });
  await expect(page.getByRole("alert").filter({ hasText: "not an MP4" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Make my short" })).toBeDisabled();
});

test("upload a video, pick a style, and get a captioned 9:16 short", async ({ page }) => {
  test.setTimeout(RENDER_TIMEOUT_MS + 300_000);
  await login(page);
  await openUploadTab(page);
  await page.getByTestId("style-highlight").click();
  await expect(page.getByRole("radio", { name: "Highlight", exact: true })).toBeChecked();

  await page.getByLabel("Video file").setInputFiles(sourceVideo());
  const bar = page.getByRole("progressbar", { name: "Upload progress" });
  await expect(bar).toBeVisible();
  await expect(page.getByTestId("upload-status")).toContainText("Ready", { timeout: 120_000 });
  await expect(bar).toHaveAttribute("aria-valuenow", "100");

  await page.getByLabel("Hook text (optional)").fill("E2E hook title");
  await page.getByRole("button", { name: "Make my short" }).click();
  await page.waitForURL((url) => url.pathname.startsWith("/jobs/"));

  // The job page lists the upload pipeline's stages, not the topic pipeline's.
  const stages = page.getByRole("list", { name: "Render stages" }).first();
  await expect(stages).toContainText("Transcribe");
  await expect(stages).toContainText("Cut");
  await expect(stages).not.toContainText("Script");

  await expect(page.getByRole("link", { name: "captions.srt" })).toBeVisible({ timeout: RENDER_TIMEOUT_MS });
  const video = page.locator("video");
  await expect
    .poll(() => video.evaluate((el) => (el as HTMLVideoElement).readyState), { timeout: 30_000 })
    .toBeGreaterThanOrEqual(1);
  expect(await video.evaluate((el) => (el as HTMLVideoElement).videoWidth)).toBe(1080);
  expect(await video.evaluate((el) => (el as HTMLVideoElement).videoHeight)).toBe(1920);

  const id = new URL(page.url()).pathname.split("/").pop();
  const job = await (await page.request.get(`/api/jobs/${id}`)).json();
  expect(job.source_upload_id).toBeTruthy();
  expect(job.template).toBe("highlight");
  expect(job.options.hook_text).toBe("E2E hook title");
  expect(job.result.duration_ms).toBeLessThan(job.result.source_duration_ms);
  // Upload jobs do not offer caption editing or re-exports yet.
  await expect(page.getByRole("button", { name: "Re-render with edits" })).toHaveCount(0);
});
