import { execFileSync } from "node:child_process";
import { resolve } from "node:path";
import { expect, test, type Page } from "@playwright/test";

// Run with the dashboard and API pointed at the same disposable, migrated PostgreSQL database.
// E2E_PROJECT_PYTHON selects a Python with the Studio dependencies installed.
test.skip(!process.env.E2E_PROJECT_TEST_DATABASE_URL, "Set E2E_PROJECT_TEST_DATABASE_URL for isolated project fixtures.");
let fixture: {
  ready: string; pending: string; silent: string; ownerKey: string; otherKey: string;
  assembled: string; first: string; second: string; master: string; singleAsset: string;
};

test.beforeAll(() => {
  fixture = JSON.parse(execFileSync(process.env.E2E_PROJECT_PYTHON || "python3", ["e2e/project_opener_fixture.py"], {
    env: { ...process.env, PYTHONPATH: resolve("../src") },
    encoding: "utf8",
  }));
});

async function login(page: Page, key: string) {
  const response = await page.request.post("/api/auth", { headers: { Origin: new URL(process.env.E2E_BASE_URL || "http://localhost:3100").origin }, data: { api_key: key } });
  expect(response.status()).toBe(200);
}

for (const staleKey of [false, true]) {
  test(`sign-in returns the owner to the linked project and source (${staleKey ? "stale key" : "no key"})`, async ({ page, baseURL }) => {
    if (staleKey) {
      await page.context().addCookies([{ name: "vs_key", value: "vs_expired_project_test", url: baseURL! }]);
    }
    const suffix = `/projects/${fixture.ready}?asset=${fixture.singleAsset}&composition=${fixture.ready.slice(0, 5)}`;
    await page.goto(suffix);
    await expect(page.getByRole("heading", { name: "Sign in to AIVIDIO" })).toBeVisible();
    await page.getByRole("tab", { name: "API key", exact: true }).click();
    await page.getByLabel("API key", { exact: true }).fill(fixture.ownerKey);
    await page.getByRole("button", { name: "Log in with API key", exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname + url.search === suffix);
    await expect(page.getByRole("heading", { name: "Interview rough cut" })).toBeVisible();
    await expect(page.getByRole("region", { name: "Selected media" }).getByText("Interview-source.wav")).toBeVisible();
  });
}

test("the primary composition shows the edited duration and words", async ({ page }) => {
  await login(page, fixture.ownerKey);
  for (const suffix of ["", `?composition=${fixture.ready.slice(0, 5)}`, `?composition=${fixture.ready}`]) {
    await page.goto(`/projects/${fixture.ready}${suffix}`);
    await expect(page.getByRole("heading", { name: "Interview rough cut" })).toBeVisible();
    const composition = page.getByRole("region", { name: "Primary composition" });
    await expect(composition.getByText("0:03")).toBeVisible();
    await expect(composition.getByText("/Interviews")).toBeVisible();
    const transcript = page.getByRole("region", { name: "Edited transcript" });
    await expect(transcript.getByText("Keep this.", { exact: true })).toBeVisible();
    expect((await page.content()).includes(fixture.ownerKey)).toBe(false);
    await expect(page.getByText("Outtake.", { exact: false })).toHaveCount(0);
  }
});

test("a project without a transcript can be renamed", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page, fixture.ownerKey);
  await page.goto(`/projects/${fixture.pending}`);
  await expect(page.getByText("This project has no transcript yet.")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByText("Rename project", { exact: true }).click();
  const name = page.getByLabel("Project name");
  await name.fill("   ");
  await page.getByRole("button", { name: "Save name" }).click();
  await expect(page.getByText("Enter a name between 1 and 200 characters.")).toBeVisible();
  await name.fill("Final interview");
  await page.getByRole("button", { name: "Save name" }).click();
  await expect(page.getByRole("heading", { name: "Final interview" })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Final interview" })).toBeVisible();
});

test("a completed transcript with no words has a distinct empty state", async ({ page }) => {
  await login(page, fixture.ownerKey);
  await page.goto(`/projects/${fixture.silent}`);
  await expect(page.getByText("This composition has no spoken words.")).toBeVisible();
});

test("a media search result opens its source file in the project", async ({ page, baseURL }) => {
  const apiUrl = process.env.E2E_PROJECT_API_URL;
  test.skip(!apiUrl, "Set E2E_PROJECT_API_URL and configure the API's Studio web origin for the mounted dashboard.");
  const response = await page.request.get(`${apiUrl}/v1/descript/search`, {
    headers: { Authorization: `Bearer ${fixture.ownerKey}` },
    params: { query: "Interview-source", type: "audio" },
  });
  expect(response.status()).toBe(200);
  const { results } = await response.json();
  expect(results).toHaveLength(1);
  const url = new URL(results[0].url);
  expect(url.origin).toBe(new URL(baseURL!).origin);
  await login(page, fixture.ownerKey);
  await page.goto(url.href);
  await expect(page.getByRole("heading", { name: "Interview rough cut" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Selected media" }).getByText("Interview-source.wav")).toBeVisible();
  url.searchParams.set("asset", crypto.randomUUID());
  await page.goto(url.href);
  await expect(page.getByRole("heading", { name: "Project not found" })).toBeVisible();
});

test("each retained search result selects its original in the assembled project", async ({ page, baseURL }) => {
  const apiUrl = process.env.E2E_PROJECT_API_URL;
  test.skip(!apiUrl, "Set E2E_PROJECT_API_URL and the Studio web origin to test search result links.");
  const response = await page.request.get(`${apiUrl}/v1/descript/search`, {
    headers: { Authorization: `Bearer ${fixture.ownerKey}` },
    params: { query: "Field take", type: "video" },
  });
  expect(response.status()).toBe(200);
  const { results }: { results: { asset_id: string; name: string; url: string }[] } = await response.json();
  const names = new Map([[fixture.first, "Camera A/Field take.mov"], [fixture.second, "Camera B/Field take.mov"]]);
  expect(results.map(hit => hit.asset_id).sort()).toEqual([...names.keys()].sort());
  await login(page, fixture.ownerKey);
  for (const hit of results) {
    expect(hit.name).toBe(names.get(hit.asset_id));
    expect(hit.url).toBe(new URL(`/projects/${fixture.assembled}?asset=${hit.asset_id}`, baseURL).href);
    await page.goto(hit.url);
    await expect(page.getByRole("heading", { name: "Field assembly" })).toBeVisible();
    const selected = page.getByRole("region", { name: "Selected media" });
    await expect(selected.getByText(hit.name, { exact: true })).toBeVisible();
    await expect(selected.getByText(results.find(other => other.asset_id !== hit.asset_id)!.name)).toHaveCount(0);
    await expect(page.getByText("Assembly-master.mp4")).toHaveCount(0);
  }
  for (const uid of [fixture.master, fixture.singleAsset]) {
    await page.goto(`/projects/${fixture.assembled}?asset=${uid}`);
    await expect(page.getByRole("heading", { name: "Project not found" })).toBeVisible();
  }
  await login(page, fixture.otherKey);
  await page.goto(results[0].url);
  await expect(page.getByRole("heading", { name: "Project not found" })).toBeVisible();
});

test("missing projects, invalid compositions, and foreign workspaces reveal no project data", async ({ page }) => {
  await login(page, fixture.ownerKey);
  for (const path of [crypto.randomUUID(), "bad-id", `${fixture.ready}?composition=unknown`]) {
    await page.goto(`/projects/${path}`);
    await expect(page.getByRole("heading", { name: "Project not found" })).toBeVisible();
  }
  await login(page, fixture.otherKey);
  await page.goto(`/projects/${fixture.ready}`);
  await expect(page.getByRole("heading", { name: "Project not found" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Interview rough cut" })).toHaveCount(0);
  await expect(page.getByText("Keep this.")).toHaveCount(0);
});

test("renaming uses the workspace signed in at save time", async ({ page }) => {
  await login(page, fixture.ownerKey);
  await page.goto(`/projects/${fixture.ready}`);
  await page.getByText("Rename project", { exact: true }).click();
  await page.getByLabel("Project name").fill("Changed from another workspace");
  await login(page, fixture.otherKey);
  await Promise.all([
    page.waitForResponse((res) => res.request().method() === "POST" && res.url().endsWith(`/projects/${fixture.ready}`)),
    page.getByRole("button", { name: "Save name" }).click(),
  ]);
  await login(page, fixture.ownerKey);
  await page.goto(`/projects/${fixture.ready}`);
  await expect(page.getByRole("heading", { name: "Interview rough cut" })).toBeVisible();
});
