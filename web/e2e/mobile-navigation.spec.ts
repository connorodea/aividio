import { expect, test } from "@playwright/test";

const apiKey = process.env.E2E_API_KEY ?? "";
test.skip(!apiKey, "Set E2E_API_KEY to a disposable local workspace key.");

test("mobile navigation keeps focus inside and restores it on close", async ({ page, context, baseURL }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await context.addCookies([{ name: "vs_key", value: apiKey, url: baseURL! }]);
  await page.route("**/api/**", (route) => route.fulfill({ status: 200, json: {} }));
  await page.goto("/", { waitUntil: "networkidle" });

  const menu = page.getByRole("button", { name: "Open menu" });
  const close = page.getByRole("button", { name: "Close menu" });
  const sidebar = page.locator("#sidebar");
  const background = page.locator("main").locator("..");
  await menu.click();
  await expect(close).toBeFocused();
  await expect(page.getByRole("dialog", { name: "Main" })).toHaveAttribute("aria-modal", "true");
  await expect(background).toHaveAttribute("inert", "");

  const first = sidebar.locator("a[href], button:not([disabled])").first();
  const last = sidebar.locator("a[href], button:not([disabled])").last();
  await first.focus();
  await page.keyboard.press("Shift+Tab");
  await expect(last).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(first).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(menu).toBeFocused();
  await expect(background).not.toHaveAttribute("inert", "");

  await menu.click();
  await sidebar.getByRole("link", { name: "Video Studio" }).click();
  await expect(menu).toBeFocused();
  await expect(background).not.toHaveAttribute("inert", "");

  await menu.click();
  await sidebar.getByRole("link", { name: "Library" }).click();
  await expect(page).toHaveURL(/\/library/);
  await page.goBack();
  await expect(page.getByRole("button", { name: "Open menu" })).toHaveAttribute("aria-expanded", "false");

  await menu.click();
  await page.goForward();
  await page.goBack();
  await expect(page.getByRole("button", { name: "Open menu" })).toHaveAttribute("aria-expanded", "false");

  await menu.click();
  await expect(close).toBeFocused();
  await sidebar.getByRole("link", { name: "Create" }).click();
  await expect(menu).toBeFocused();
  await expect(background).not.toHaveAttribute("inert", "");

  await menu.click();
  await expect(close).toBeFocused();
  await page.setViewportSize({ width: 1200, height: 800 });
  await expect(background).not.toHaveAttribute("inert", "");
  await expect(sidebar.getByRole("link", { name: "Create" })).toBeFocused();
});

test("mobile navigation can scroll on a short screen", async ({ page, context, baseURL }) => {
  await page.setViewportSize({ width: 320, height: 240 });
  await context.addCookies([{ name: "vs_key", value: apiKey, url: baseURL! }]);
  await page.route("**/api/**", (route) => route.fulfill({ status: 200, json: {} }));
  await page.goto("/", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "Open menu" }).click();
  const logout = page.getByRole("button", { name: "Log out" });
  await logout.scrollIntoViewIfNeeded();
  const box = await logout.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.y + box!.height).toBeLessThanOrEqual(240);
});
