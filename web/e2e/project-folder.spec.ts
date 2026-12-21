import { expect, test } from "@playwright/test";

const {
  E2E_PROJECT_FOLDER_ID: folder,
  E2E_PROJECT_FOLDER_CHILD_ID: child,
  E2E_PROJECT_FOLDER_PROJECT_ID: project,
  E2E_PAGED_PROJECT_FOLDER_ID: paged,
  E2E_RECIPIENT_KEY: owner,
  E2E_FOREIGN_KEY: foreign,
} = process.env;

test("signing in returns to a project folder and opens its child folders and projects", async ({ page }) => {
  test.skip(!folder || !child || !project || !owner, "Provide a project folder containing a child folder and a project.");
  const path = `/project-folders/${folder}`;
  await page.goto(path);
  await expect(page).toHaveURL(url => url.pathname === "/login" && url.searchParams.get("projectFolder") === folder);
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await Promise.all([
    page.waitForURL(url => url.pathname === path),
    page.getByRole("button", { name: "Log in with API key", exact: true }).click(),
  ]);
  expect(await page.content()).not.toContain(owner!);

  const subfolder = page.getByRole("region", { name: "Folders" }).locator(`a[href="/project-folders/${child}"]`);
  const subfolderName = await subfolder.innerText();
  await subfolder.click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(subfolderName);
  await page.goBack();
  const entry = page.getByRole("region", { name: "Projects" }).locator(`a[href="/projects/${project}"]`);
  const projectName = await entry.innerText();
  await Promise.all([
    page.waitForURL(url => url.pathname === `/projects/${project}`),
    entry.click(),
  ]);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(projectName);
});

test("an invalid page link returns the owner to the first page, and another workspace receives 404", async ({ page, context, baseURL }) => {
  test.skip(!folder || !owner || !foreign || !baseURL, "Provide a project folder and two workspace keys.");
  const path = `/project-folders/${folder}`;
  await context.addCookies([{ name: "vs_key", value: owner!, url: baseURL! }]);
  await page.goto(`${path}?cursor=invalid`);
  await page.getByRole("link", { name: "Open the first page" }).click();
  await expect(page).toHaveURL(url => url.pathname === path && !url.search);
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await context.addCookies([{ name: "vs_key", value: foreign!, url: baseURL! }]);
  expect((await page.request.get(path)).status()).toBe(404);
});

test("a URL in the project-folder sign-in field stays on the local dashboard", async ({ page, baseURL }) => {
  test.skip(!owner || !baseURL, "Provide a workspace key.");
  await page.route("https://elsewhere.invalid/**", route => route.abort());
  await page.goto("/login?projectFolder=https%3A%2F%2Felsewhere.invalid%2F");
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await Promise.all([
    page.waitForURL(url => url.origin === new URL(baseURL!).origin && url.pathname === "/"),
    page.getByRole("button", { name: "Log in with API key", exact: true }).click(),
  ]);
});

test("a saved second page restores the same entries after sign-out and sign-in", async ({ page, context, baseURL }) => {
  test.skip(!paged || !owner || !baseURL, "Provide an owner and a project folder with at least two pages.");
  const path = `/project-folders/${paged}`;
  await page.setViewportSize({ width: 375, height: 812 });
  await context.addCookies([{ name: "vs_key", value: owner!, url: baseURL! }]);
  await page.goto(path);
  const links = page.getByRole("region").getByRole("link");
  const firstPage = await links.evaluateAll(entries => entries.map(entry => entry.getAttribute("href")));
  expect(firstPage.length).toBeGreaterThan(0);
  await page.getByRole("link", { name: "Next page" }).click();
  await expect(page).toHaveURL(url => url.pathname === path && !!url.searchParams.get("cursor"));
  await expect(links.first()).toBeVisible();
  const secondPage = await links.evaluateAll(entries => entries.map(entry => entry.getAttribute("href")));
  expect(secondPage.every(link => !firstPage.includes(link))).toBe(true);
  const saved = new URL(page.url());
  expect((await page.request.post("/logout", { headers: { Origin: new URL(baseURL!).origin }, maxRedirects: 0 })).status()).toBe(303);
  await page.goto(saved.href);
  await expect(page).toHaveURL(url => url.pathname === "/login" &&
    url.searchParams.get("projectFolder") === paged &&
    url.searchParams.get("cursor") === saved.searchParams.get("cursor"));
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await Promise.all([
    page.waitForURL(saved.href),
    page.getByRole("button", { name: "Log in with API key", exact: true }).click(),
  ]);
  await expect(links).toHaveCount(secondPage.length);
  expect(await links.evaluateAll(entries => entries.map(entry => entry.getAttribute("href")))).toEqual(secondPage);
});

test("a cursor issued for another folder offers the first page of the requested folder", async ({ page, context, baseURL }) => {
  test.skip(!folder || !paged || !owner || !baseURL, "Provide a folder and a different paginated folder.");
  await context.addCookies([{ name: "vs_key", value: owner!, url: baseURL! }]);
  await page.goto(`/project-folders/${paged}`);
  const next = await page.getByRole("link", { name: "Next page" }).getAttribute("href");
  const path = `/project-folders/${folder}`;
  await page.goto(path + new URL(next!, baseURL).search);
  await expect(page.getByRole("heading", { name: "Invalid folder page" })).toBeVisible();
  await page.getByRole("link", { name: "Open the first page" }).click();
  await expect(page).toHaveURL(url => url.pathname === path && !url.search);
});

test("sign-in discards malformed, oversized and duplicate folder cursors", async ({ page }) => {
  test.skip(!folder || !owner, "Provide a project folder and owner key.");
  const path = `/project-folders/${folder}`;
  for (const query of ["cursor=%2F%2Felsewhere.invalid", "cursor=" + "A".repeat(2052), "cursor=a&cursor=b"]) {
    await page.goto(`${path}?${query}`);
    await expect(page).toHaveURL(url => url.pathname === "/login" &&
      url.searchParams.get("projectFolder") === folder && !url.searchParams.has("cursor"));
  }
  await page.goto(`/login?projectFolder=${folder}&cursor=%2F%2Felsewhere.invalid`);
  await page.getByRole("tab", { name: "API key", exact: true }).click();
  await page.getByLabel("API key", { exact: true }).fill(owner!);
  await Promise.all([
    page.waitForURL(url => url.pathname === path && !url.search),
    page.getByRole("button", { name: "Log in with API key", exact: true }).click(),
  ]);
});
