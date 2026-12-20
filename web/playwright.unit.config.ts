import { defineConfig } from "@playwright/test";

// Unit tests for browser-side libraries (web/unit). They use no browser page: `pnpm test:unit`.
export default defineConfig({
  testDir: "./unit",
  timeout: 10_000,
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: 0,
  reporter: [["list"]],
});
