import { expect, test } from "@playwright/test";

const { E2E_PRIVATE_PUBLISH_SLUG: slug, E2E_RECIPIENT_KEY: owner, E2E_FOREIGN_KEY: foreign } = process.env;
test.skip(!slug || !owner || !foreign, "Set a local private publication and its test workspace keys.");

test("a private share page plays the signed render and its pinned captions only for the owner", async ({ page, baseURL }) => {
  const path = `/published/${slug}`;
  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Sign in to AIVIDIO" })).toBeVisible();
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await page.getByRole("button", { name: "Log in with API key", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/published/${slug}$`), { timeout: 30_000 });
  const video = page.locator("video");
  await expect(video).toBeVisible({ timeout: 30_000 });
  const src = await video.getAttribute("src");
  const media = await page.request.get(src!, { headers: { Range: "bytes=0-31" } });
  expect(media.status()).toBe(206);
  expect((await media.body()).subarray(4, 8).toString()).toBe("ftyp");
  const captions = await page.request.get((await video.locator("track").getAttribute("src"))!);
  expect(captions.status()).toBe(200);
  expect(await captions.text()).toMatch(/^WEBVTT\s+[\s\S]*-->/);
  expect((await page.content()).includes(owner!)).toBe(false);
  expect((await page.request.post("/api/auth", { headers: { Origin: new URL(baseURL!).origin }, data: { api_key: foreign } })).status()).toBe(200);
  expect((await page.request.get(src!)).status()).toBe(404);
  await page.goto(path);
  await expect(page.locator("video")).toHaveCount(0);
});
