import { expect, test } from "@playwright/test";

// Use an allowlisted partner and a separate disposable recipient on the local acceptance stack.
const { E2E_PROJECT_API_URL: api, E2E_PARTNER_ID: issuer, E2E_PARTNER_KEY: issuerKey,
  E2E_RECIPIENT_KEY: recipientKey, E2E_PARTNER_SOURCE: source } = process.env;
test.skip(!api || !issuer || !issuerKey || !recipientKey || !source, "Set the local partner handoff fixtures.");

test("the signed-out recipient retains the link through login and can confirm it once", async ({ page, request, baseURL }) => {
  const name = `Audio interview ${crypto.randomUUID().slice(0, 8)}`;
  const partner = { Authorization: `Bearer ${issuerKey}` };
  const response = await request.post(`${api}/v1/descript/edit_in_descript/schema`, {
    headers: partner,
    data: { partner_drive_id: issuer, project_schema: { schema_version: "1.0.0", files: [{ uri: source, name }] } },
  });
  expect(response.status()).toBe(201);
  const { url } = await response.json();
  const issued = new URL(url);
  expect(issued.origin).toBe(new URL(baseURL!).origin);
  const token = issued.hash.split("=")[1];
  const requests: string[] = [];
  page.on("request", (r) => requests.push(r.url().split("#")[0]));
  await page.goto(url);
  await expect(page.getByRole("heading", { name: "Sign in to AIVIDIO" })).toBeVisible();
  expect(new URL(page.url()).hash === issued.hash).toBe(true);
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(recipientKey!);
  await page.getByRole("button", { name: "Log in with API key", exact: true }).click();
  await expect(page.getByText(name, { exact: true })).toBeVisible();
  expect(new URL(page.url()).hash === issued.hash).toBe(true);
  expect((await page.content()).includes(source!)).toBe(false);
  const forged = await page.request.post("/api/partner-import/preview", {
    headers: { Origin: "https://unrelated.example", "Sec-Fetch-Site": "cross-site" }, data: { nonce: token },
  });
  expect(forged.status()).toBe(403);
  await page.getByLabel("Project folder").fill("/Partner imports");
  await page.getByRole("button", { name: "Import project", exact: true }).click();
  await expect.poll(() => new URL(page.url()).pathname, { timeout: 90_000 }).toMatch(/^\/projects\/[a-f\d-]{36}$/);
  await expect(page.getByRole("heading", { name })).toBeVisible();
  await expect(page.getByText("/Partner imports", { exact: true })).toBeVisible();
  const projectId = new URL(page.url()).pathname.split("/").at(-1);
  expect((await request.get(`${api}/v1/studio/projects/${projectId}`, { headers: partner })).status()).toBe(404);
  await page.goto(url);
  await expect(page.getByRole("alert").filter({ hasText: "expired or has already been used" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Import project" })).toHaveCount(0);
  expect(requests.some((u) => u.includes(token) || u.includes(source!))).toBe(false);
});

test("switching links clears the old form and ignores late preview responses", async ({ page, request, baseURL }) => {
  const headers = { Authorization: `Bearer ${issuerKey}` };
  async function issue(name: string): Promise<string> {
    const issued = await request.post(`${api}/v1/descript/edit_in_descript/schema`, {
      headers,
      data: { partner_drive_id: issuer, project_schema: { schema_version: "1.0.0", files: [{ uri: source, name }] } },
    });
    expect(issued.status()).toBe(201);
    return (await issued.json()).url;
  }
  const suffix = crypto.randomUUID().slice(0, 8);
  const [firstName, secondName] = [`First interview ${suffix}`, `Second interview ${suffix}`];
  const first = new URL(await issue(firstName)), second = new URL(await issue(secondName));
  expect((await page.request.post("/api/auth", { headers: { Origin: new URL(baseURL!).origin }, data: { api_key: recipientKey } })).status()).toBe(200);
  await page.goto(first.href);
  await expect(page.getByText(firstName, { exact: true })).toBeVisible();
  await page.getByLabel("Project folder").fill("/First folder");
  // Even a click before the browser delivers hashchange must not submit the old form.
  await page.evaluate((hash) => {
    const form = document.getElementById("folder")?.closest("form");
    if (!form) throw new Error("Import confirmation form is missing");
    window.location.hash = hash;
    form.requestSubmit();
  }, second.hash);
  await expect(page.getByText(secondName, { exact: true })).toBeVisible();
  await expect(page.getByLabel("Project folder")).toHaveValue("/");

  let previewStarted!: () => void;
  let allowResponse!: () => void;
  const started = new Promise<void>((resolve) => { previewStarted = resolve; });
  const release = new Promise<void>((resolve) => { allowResponse = resolve; });
  await page.route("**/api/partner-import/preview", async (route) => {
    if (route.request().postDataJSON().nonce !== first.hash.split("=")[1]) return route.continue();
    const response = await route.fetch();
    previewStarted();
    await release;
    await route.fulfill({ response });
  });
  await page.goto(first.href);
  await started;
  await expect(page.getByRole("button", { name: "Import project" })).toHaveCount(0);
  await page.goto(second.href);
  await expect(page.getByText(secondName, { exact: true })).toBeVisible();
  const lateResponse = page.waitForResponse((r) => r.url().endsWith("/api/partner-import/preview"));
  allowResponse();
  await lateResponse;
  await expect(page.getByText(firstName, { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Import project" }).click();
  await expect(page.getByRole("heading", { name: secondName })).toBeVisible({ timeout: 90_000 });
  const stillAvailable = await request.post(`${api}/v1/studio/partner-handoffs/preview`, {
    headers: { Authorization: `Bearer ${recipientKey}` }, data: { nonce: first.hash.split("=")[1] },
  });
  expect(stillAvailable.status()).toBe(200);
  expect((await stillAvailable.json()).name).toBe(firstName);
});
