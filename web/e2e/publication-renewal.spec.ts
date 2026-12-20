import { expect, test } from "@playwright/test";

const api = process.env.E2E_PUBLICATION_TEST_API;
const project = process.env.E2E_PUBLICATION_TEST_PROJECT;
const key = process.env.E2E_PUBLICATION_TEST_KEY;
test.skip(!api || !/^http:\/\/127\.0\.0\.1:\d+$/.test(api) || !project || !key ||
  process.env.E2E_PUBLICATION_SHORT_TTL !== "1", "Requires a loopback media fixture with a short ticket lifetime.");

test("a delayed share player reads its pinned revision after ticket expiry without reloading", async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${key}` };
  const posted = await request.post(`${api}/v1/descript/jobs/publish`, {
    headers, data: { project_id: project, access_level: "unlisted" },
  });
  expect(posted.status()).toBe(201);
  const { job_id: job } = await posted.json();
  const get = async () => (await request.get(`${api}/v1/descript/jobs/${job}`, { headers })).json();
  await expect.poll(async () => (await get()).job_state, { timeout: 45_000 }).toBe("stopped");
  const { result } = await get();
  expect(result.status).toBe("success");

  let release!: () => void;
  let started!: () => void;
  const delayed = new Promise<void>(resolve => { release = resolve; });
  const pending = new Promise<void>(resolve => { started = resolve; });
  await page.route("**/published/*/media?**", async route => {
    started();
    await delayed;
    await route.continue();
  });

  await page.goto(new URL(result.share_url).pathname, { waitUntil: "domcontentloaded" });
  const video = page.locator("video");
  const src = (await video.getAttribute("src"))!;
  const track = (await video.locator("track").getAttribute("src"))!;
  const original = await video.elementHandle();
  const direct = new URL(result.download_url);
  const legacy = new URL(src, page.url());
  legacy.searchParams.delete("revision");
  legacy.searchParams.set("ticket", direct.pathname.split("/").pop()!);
  try {
    await video.evaluate((v: HTMLVideoElement) => {
      v.muted = true;
      v.textTracks[0].mode = "showing";
      void v.play().catch(() => {});
    });
    await pending;
    const delay = Date.parse(result.download_url_expires_at) - Date.now() + 1000;
    expect(delay).toBeLessThan(10_000);
    if (delay > 0) await page.waitForTimeout(delay);
    expect((await request.get(result.download_url, { headers: { Range: "bytes=0-31" } })).status()).toBe(403);
    expect((await request.get(legacy.toString())).status()).toBe(403);
  } finally {
    release();
  }
  await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.currentTime)).toBeGreaterThan(0);
  expect(await video.evaluate((v: HTMLVideoElement) => v.error?.code ?? 0)).toBe(0);
  expect(await video.evaluate((v: HTMLVideoElement) => v.paused)).toBe(false);
  await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.textTracks[0].cues?.length ?? 0))
    .toBeGreaterThan(0);
  expect(await video.evaluate((v: HTMLVideoElement) => v.textTracks[0].mode)).toBe("showing");
  await video.evaluate((v: HTMLVideoElement) => { v.pause(); v.currentTime = Math.min(1, v.duration / 2); });
  await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.seeking)).toBe(false);
  const position = await video.evaluate((v: HTMLVideoElement) => v.currentTime);
  expect((await request.get(src, { headers: { Range: "bytes=32-63" } })).status()).toBe(206);
  expect(await (await request.get(track)).text()).toContain("Color bars.");
  expect(await original!.evaluate((v: HTMLVideoElement) => ({
    connected: v.isConnected, paused: v.paused, position: v.currentTime, captions: v.textTracks[0].mode,
  }))).toEqual({ connected: true, paused: true, position, captions: "showing" });
  await expect(video).toHaveAttribute("src", src);
});
