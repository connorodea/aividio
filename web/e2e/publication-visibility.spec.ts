import { expect, test } from "@playwright/test";

const origin = process.env.E2E_PUBLICATION_TEST_API;
const project = process.env.E2E_PUBLICATION_TEST_PROJECT;
const key = process.env.E2E_PUBLICATION_TEST_KEY;
test.skip(!origin || !/^http:\/\/127\.0\.0\.1:\d+$/.test(origin) || !project || !key,
  "Set the generated publication fixture on loopback.");

test("a visitor can play an unlisted or public cut until the owner withdraws sharing", async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${key}` };
  async function publish(level: string) {
    const queued = await request.post(`${origin}/v1/descript/jobs/publish`, {
      headers, data: { project_id: project, access_level: level },
    });
    expect(queued.status()).toBe(201);
    const { job_id: id } = await queued.json();
    const job = `${origin}/v1/descript/jobs/${id}`;
    await expect.poll(async () => (await (await request.get(job, { headers })).json()).job_state,
      { timeout: 45000 }).toBe("stopped");
    const { result } = await (await request.get(job, { headers })).json();
    expect(result.status).toBe("success");
    return { path: new URL(result.share_url).pathname, download: result.download_url as string };
  }

  const first = await publish("unlisted");
  await page.goto(first.path);
  const player = page.locator("video");
  await expect(player).toBeVisible();
  await expect(page.locator('meta[name="robots"]')).toHaveAttribute("content", /noindex/);
  const src = (await player.getAttribute("src"))!;
  const captions = (await player.locator("track").getAttribute("src"))!;
  const range = await request.get(src, { headers: { Range: "bytes=0-31" } });
  expect(range.status()).toBe(206);
  expect((await range.body()).subarray(4, 8).toString()).toBe("ftyp");
  expect(await (await request.get(captions)).text()).toContain("Color bars.");
  expect((await page.context().cookies()).find(c => c.name === "vs_key")).toBeUndefined();

  const shared = await publish("public");
  expect(shared.path).toBe(first.path);
  await page.reload();
  await expect(page.locator('meta[name="robots"]')).toHaveAttribute("content", /^index,/);
  const sharedSrc = (await player.getAttribute("src"))!;
  expect((await request.get(src)).status()).toBe(403);
  expect((await request.get(shared.download)).status()).toBe(200);

  const closed = await publish("private");
  expect(closed.path).toBe(first.path);
  expect((await request.get(sharedSrc)).status()).toBe(404);
  expect((await request.get(shared.download + "?captions=true")).status()).toBe(404);
  await page.goto(first.path);
  await expect(page.getByRole("heading", { name: "Sign in to AIVIDIO" })).toBeVisible();
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(key!);
  await page.getByRole("button", { name: "Log in with API key", exact: true }).click();
  await expect(player).toBeVisible();
  await expect(page.getByText(/^Private ·/)).toBeVisible();
});
