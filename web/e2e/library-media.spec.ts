import { expect, test } from "@playwright/test";

const { E2E_LIBRARY_IMAGE_ID: asset, E2E_RECIPIENT_KEY: owner, E2E_FOREIGN_KEY: foreign } = process.env;
test.skip(!asset || !owner || !foreign, "Set an imported PNG and two local workspace keys.");

test("a private library file opens after login and supports seeking only in its own workspace", async ({ page, baseURL }) => {
  const path = `/library/${asset}`;
  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Sign in to AIVIDIO" })).toBeVisible();
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await page.getByRole("button", { name: "Log in with API key", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/library/${asset}$`));
  await expect.poll(() => page.locator("img").evaluateAll(images => images.some(i => i instanceof HTMLImageElement && i.naturalWidth > 0))).toBe(true);
  const partial = await page.request.get(path, { headers: { Range: "bytes=0-7" } });
  expect(partial.status()).toBe(206);
  expect((await partial.body()).toString("hex")).toBe("89504e470d0a1a0a");
  expect(partial.headers()["cache-control"]).toContain("no-store");
  expect((await page.request.post("/api/auth", { headers: { Origin: new URL(baseURL!).origin }, data: { api_key: foreign } })).status()).toBe(200);
  expect((await page.request.get(path)).status()).toBe(404);
});
