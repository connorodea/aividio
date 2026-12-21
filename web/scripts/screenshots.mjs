// Visual QA: full-page screenshots of every page at desktop and phone sizes, light and dark.
// Usage: BASE=http://localhost:3200 KEY=... OUT=../docs/design/screenshots node scripts/screenshots.mjs [jobId...]
import { chromium } from "@playwright/test";
import { mkdirSync } from "node:fs";

const BASE = process.env.BASE ?? "http://localhost:3200";
const KEY = process.env.KEY ?? "";
const OUT = process.env.OUT ?? "../docs/design/screenshots";
const ONLY = process.env.ONLY ? process.env.ONLY.split(",") : null;
mkdirSync(OUT, { recursive: true });

const sizes = [
  { name: "desktop", viewport: { width: 1440, height: 900 } },
  { name: "mobile", viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 2 },
];
const schemes = ["light", "dark"];

const browser = await chromium.launch({ channel: process.env.CHANNEL ?? "chrome" });

async function jobIds(page) {
  const jobs = await (await page.request.get(`${BASE}/api/jobs`)).json();
  const pick = (f) => jobs.find(f)?.id;
  return {
    "job-ready": pick((j) => j.status === "succeeded" && !j.purged_at && j.result?.height === 1920),
    "job-failed": pick((j) => j.status === "failed"),
    "job-deleted": pick((j) => j.purged_at),
    "job-rendering": pick((j) => j.status === "running" || j.status === "queued"),
  };
}

for (const size of sizes) {
  for (const scheme of schemes) {
    const ctx = await browser.newContext({ ...size, colorScheme: scheme });
    const page = await ctx.newPage();
    const shot = async (name, path, opts = {}) => {
      if (ONLY && !ONLY.includes(name)) return;
      await page.goto(`${BASE}${path}`, { waitUntil: "networkidle" }).catch(() => {});
      await page.waitForTimeout(opts.wait ?? 900);
      const file = `${OUT}/${name}-${size.name}-${scheme}.png`;
      await page.screenshot({ path: file, fullPage: opts.full ?? true });
      console.log(file);
    };
    await shot("login", "/login");
    if (ONLY && !ONLY.includes("login")) await page.goto(`${BASE}/login`);
    await page.fill("#api-key", "vs_wrong_key_123456");
    await page.click("button[type=submit]");
    await page.waitForTimeout(1200);
    if (!ONLY || ONLY.includes("login-error"))
      await page.screenshot({ path: `${OUT}/login-error-${size.name}-${scheme}.png`, fullPage: true });
    await shot("help", "/help");
    await page.request.post(`${BASE}/api/auth`, { data: { api_key: KEY } });
    await shot("create", "/", { wait: 3000 });
    await shot("library", "/library", { wait: 3000, full: false });
    await shot("stats", "/stats");
    await shot("settings", "/settings");
    const ids = await jobIds(page);
    for (const [name, id] of Object.entries(ids)) if (id) await shot(name, `/jobs/${id}`, { wait: 2500 });
    if (size.name === "mobile" && (!ONLY || ONLY.includes("drawer"))) {
      await page.goto(`${BASE}/library`);
      await page.getByRole("button", { name: "Open menu" }).click();
      await page.waitForTimeout(400);
      await page.screenshot({ path: `${OUT}/drawer-${size.name}-${scheme}.png` });
    }
    await ctx.close();
  }
}
await browser.close();
