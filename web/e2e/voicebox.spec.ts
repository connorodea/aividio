import { expect, test, type Page } from "@playwright/test";

// Settings → Integrations → Voicebox (VS-11-005). Needs a running API + dashboard and E2E_API_KEY.
// E2E_VOICEBOX_URL: a real Voicebox behind a public https URL (for example a cloudflared tunnel) for the
// connect-and-pick flow; without it only the refusal paths run.
const apiKey = process.env.E2E_API_KEY ?? "";
const voiceboxUrl = process.env.E2E_VOICEBOX_URL ?? "";

test.skip(!apiKey, "E2E_API_KEY is not set; export a valid API key to run the dashboard E2E suite");
test.describe.configure({ mode: "serial" });

async function login(page: Page) {
  await page.goto("/login");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname === "/");
}

async function openIntegrations(page: Page) {
  await page.goto("/settings#integrations");
  await expect(page.getByRole("heading", { name: "Voicebox" })).toBeVisible();
  await page.getByRole("tab", { name: "On a server (https)" }).click();
}

async function disconnectIfConnected(page: Page) {
  const disconnect = page.getByRole("button", { name: "Disconnect" });
  if (await disconnect.isVisible()) {
    await disconnect.click();
    await expect(page.getByTestId("voicebox-state")).toHaveText("Not connected");
  }
}

test.beforeEach(async ({ page }) => {
  await login(page);
  await openIntegrations(page);
  await disconnectIfConnected(page);
});

test("refuses an http URL with a clear reason", async ({ page }) => {
  await page.getByLabel("Voicebox URL").fill("http://localhost:17493");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByTestId("voicebox-error")).toContainText("must start with https://");
  await expect(page.getByTestId("voicebox-state")).toHaveText("Not connected");
});

test("refuses a private address", async ({ page }) => {
  await page.getByLabel("Voicebox URL").fill("https://10.0.0.5");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByTestId("voicebox-error")).toContainText("non-public");
  await expect(page.getByTestId("voicebox-state")).toHaveText("Not connected");
});

test("an unreachable Voicebox saves, then the test says why it failed", async ({ page }) => {
  // A public name that resolves but serves no Voicebox: saved, then the test reports the failure.
  await page.getByLabel("Voicebox URL").fill("https://example.com");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByTestId("voicebox-state")).toContainText("Connected to example.com");
  const result = page.getByTestId("voicebox-test-result");
  await expect(result).toContainText("Connection failed", { timeout: 60_000 });
  await expect(result).toContainText("example.com");
  await page.getByRole("button", { name: "Disconnect" }).click();
  await expect(page.getByTestId("voicebox-state")).toHaveText("Not connected");
});

test("connects a real Voicebox, lists its voices in the picker and previews one", async ({ page }) => {
  test.skip(!voiceboxUrl, "E2E_VOICEBOX_URL is not set");
  await page.getByLabel("Voicebox URL").fill(voiceboxUrl);
  await page.getByRole("button", { name: "Connect" }).click();
  const result = page.getByTestId("voicebox-test-result");
  await expect(result).toContainText("Connected", { timeout: 60_000 });
  await expect(result).toContainText(/\d+ voices? now appears? in the voice picker/);
  await page.screenshot({ path: process.env.E2E_SHOTS ? `${process.env.E2E_SHOTS}/voicebox-settings.png` : undefined, fullPage: true });

  await page.goto("/");
  await page.getByTestId("settings-tab-voice").click();
  const select = page.getByTestId("voice-select");
  const vbOptions = select.locator('optgroup[label="Your Voicebox"] option');
  await expect(vbOptions.first()).toBeAttached();
  await expect(page.getByTestId("voice-help")).toContainText("from your Voicebox");
  const value = await vbOptions.first().getAttribute("value");
  expect(value).toMatch(/^voicebox:/);
  await select.selectOption(value!);
  const preview = page.waitForResponse((r) => r.url().includes("/api/voices/voicebox") && r.url().endsWith("/preview"), {
    timeout: 120_000,
  });
  await page.getByTestId("voice-preview").click();
  const res = await preview;
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toContain("audio/wav");
  await page.screenshot({ path: process.env.E2E_SHOTS ? `${process.env.E2E_SHOTS}/voicebox-picker.png` : undefined, fullPage: true });

  if (process.env.E2E_VOICEBOX_KEEP !== "1") {
    await openIntegrations(page);
    await page.getByRole("button", { name: "Disconnect" }).click();
    await expect(page.getByTestId("voicebox-state")).toHaveText("Not connected");
  }
});
