import { readFileSync } from "node:fs";
import path from "node:path";
import { expect, test } from "@playwright/test";

const WEB_ROOT = path.resolve(import.meta.dirname, "..");

test("purchase and auth funnel pages contain no password inputs", () => {
  const funnelPages = [
    "app/pricing/page.tsx",
    "app/pricing/PricingClient.tsx",
    "app/welcome/page.tsx",
    "app/welcome/WelcomeClient.tsx",
    "app/signup/page.tsx",
    "app/auth/magic/page.tsx",
  ];
  for (const rel of funnelPages) {
    const src = readFileSync(path.join(WEB_ROOT, rel), "utf8");
    expect(src, `${rel} must not contain a password input`).not.toMatch(/type=["']password["']/);
    expect(src, `${rel} must not reference autoComplete password`).not.toMatch(
      /autoComplete=["'](?:current|new)-password["']/,
    );
  }
  const loginSrc = readFileSync(path.join(WEB_ROOT, "app/login/page.tsx"), "utf8");
  expect(loginSrc).not.toMatch(/autoComplete=["'](?:current|new)-password["']/);
  expect(loginSrc).toContain("/api/auth/magic-link/request");
});

test("proxy allows public access to /pricing, /welcome, and /auth/magic", () => {
  const proxySrc = readFileSync(path.join(WEB_ROOT, "proxy.ts"), "utf8");
  expect(proxySrc).toContain('"/pricing"');
  expect(proxySrc).toContain('"/welcome"');
  expect(proxySrc).toContain('"/auth/magic"');
});

test("pricing page implements dark AIVIDIO conversion funnel with live Polar CTA", () => {
  const pricingSrc = readFileSync(path.join(WEB_ROOT, "app/pricing/PricingClient.tsx"), "utf8");
  expect(pricingSrc).toContain("Get AIVIDIO");
  expect(pricingSrc).toContain("/api/billing/checkout");
  expect(pricingSrc).toContain("The problem");
  expect(pricingSrc).toContain("The old ways");
  expect(pricingSrc).toContain("Or just use AIVIDIO");
  expect(pricingSrc).toContain("How it works");
  expect(pricingSrc).toContain("so viewers stay past the first three seconds");
});

test("welcome page implements 3-step guided first run using draft-safe stock visuals", () => {
  const welcomeSrc = readFileSync(path.join(WEB_ROOT, "app/welcome/WelcomeClient.tsx"), "utf8");
  expect(welcomeSrc).toContain("/api/auth/welcome");
  expect(welcomeSrc).toContain("You&apos;re in");
  expect(welcomeSrc).toContain("Describe a video");
  expect(welcomeSrc).toContain("Pick a style");
  expect(welcomeSrc).toContain('visuals: "stock"');
  expect(welcomeSrc).toContain("Download MP4");
});
