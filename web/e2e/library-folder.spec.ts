import { expect, test } from "@playwright/test";

const { E2E_LIBRARY_FOLDER_ID: folder, E2E_RECIPIENT_KEY: owner, E2E_FOREIGN_KEY: foreign } = process.env;
test.skip(!folder || !owner || !foreign, "Set a private media folder and two workspace keys.");

test("an owner can return to a library folder after sign-in and open a file", async ({ page, context }) => {
  const path = `/library/folders/${folder}`;
  await page.goto(path);
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await page.getByRole("button", { name: "Log in with API key", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`${path}$`));
  const file = page.getByRole("region", { name: "Files" }).getByRole("link").first();
  const href = await file.getAttribute("href");
  expect(href).toMatch(/^\/library\/[a-f0-9-]{36}$/);
  expect((await page.request.get(href!)).status()).toBe(200);
  const origin = new URL(page.url()).origin;
  await context.addCookies([{ name: "vs_key", value: foreign!, url: origin }]);
  expect((await page.request.get(path)).status()).toBe(404);
  expect((await page.request.get(href!)).status()).toBe(404);
});
