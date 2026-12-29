import { expect, test } from "@playwright/test";

// Supply a test tenant and a conversation with a completed render.
const apiKey = process.env.E2E_API_KEY;
const conversation = process.env.E2E_PREVIEW_CONVERSATION;

for (const width of [390, 1440]) {
  test(`render time enters the existing draft at ${width}px`, async ({ page }) => {
    test.skip(!apiKey || !conversation, "Requires a seeded preview conversation");
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/login");
    await page.getByRole("tab", { name: "API key", exact: true }).click();
    await page.getByLabel("API key").fill(apiKey!);
    await page.getByRole("button", { name: "Log in" }).click();
    await page.waitForURL((url) => url.pathname === "/");
    await page.goto(`/agent?c=${encodeURIComponent(conversation!)}`);
    await page.getByRole("button", { name: "Load preview" }).click();
    const player = page.getByLabel("Conversation render");
    const cue = page.getByRole("button", { name: "Add time to message" });
    await expect(cue).toBeEnabled();
    const render = await page.getByRole("link", { name: "View render" }).getAttribute("href");
    expect(render).toMatch(/^\/jobs\/[a-f0-9-]{36}$/i);
    await player.evaluate((element: HTMLVideoElement) => {
      if (!(element.duration > 0.5)) throw new Error("Expected a playable render");
      element.currentTime = 0.5;
    });
    await expect.poll(() => player.evaluate((element: HTMLVideoElement) =>
      !element.seeking && Math.abs(element.currentTime - 0.5) < 0.1
    ), { message: "Render did not seek to the requested time" }).toBe(true);
    const position = await player.evaluate((element: HTMLVideoElement) => element.currentTime.toFixed(2));
    const reference = `[Render ${render!.slice("/jobs/".length)} at ${position}s] `;
    const draft = page.getByLabel("Message", { exact: true });
    await draft.fill("Shorten this pause");
    await cue.focus();
    await page.keyboard.press("Enter");
    await expect(draft).toBeFocused();
    await expect(draft).toHaveValue(`Shorten this pause ${reference}`);
    await draft.fill("");
    await cue.click();
    await expect(draft).toHaveValue(reference);
    const full = "a".repeat(8000);
    await draft.fill(full);
    await cue.click();
    await expect(draft).toHaveValue(full);
    await expect(page.getByTestId("agent-problem")).toContainText("Shorten your message");
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}
