import { expect, test } from "@playwright/test";
import { resolveGuardedLinkNavigation } from "../lib/format";

const baseCheck = {
  origin: "http://127.0.0.1:3000",
  currentHref: "http://127.0.0.1:3000/settings",
  committedPathname: "/settings",
  currentSearch: "",
};

test("tracks initial navigation to a new route and suppresses duplicate in-flight clicks", () => {
  const inFlight = new Set<string>();
  const first = resolveGuardedLinkNavigation({
    ...baseCheck,
    rawHref: "/",
    inFlightPaths: inFlight,
  });
  expect(first).toEqual({ action: "track", targetKey: "/" });
  inFlight.add("/");

  // Duplicate click while "/" is still uncommitted must be suppressed to avoid
  // overlapping unknown-route + same-page DeferredRsc renders in InnerLayoutRouter.
  const duplicate = resolveGuardedLinkNavigation({
    ...baseCheck,
    rawHref: "/",
    inFlightPaths: inFlight,
  });
  expect(duplicate).toEqual({ action: "suppress" });

  // Changing target to a different uncommitted route ("/library") is still allowed.
  const alternate = resolveGuardedLinkNavigation({
    ...baseCheck,
    rawHref: "/library",
    inFlightPaths: inFlight,
  });
  expect(alternate).toEqual({ action: "track", targetKey: "/library" });
});

test("suppresses redundant click on the already-committed route", () => {
  const result = resolveGuardedLinkNavigation({
    ...baseCheck,
    rawHref: "/settings",
    inFlightPaths: new Set(),
  });
  expect(result).toEqual({ action: "suppress" });
});

test("ignores hash jumps, modified clicks, downloads, and external links", () => {
  expect(
    resolveGuardedLinkNavigation({
      ...baseCheck,
      rawHref: "#main",
      inFlightPaths: new Set(),
    }),
  ).toEqual({ action: "ignore" });

  expect(
    resolveGuardedLinkNavigation({
      ...baseCheck,
      rawHref: "/settings#keys",
      inFlightPaths: new Set(),
    }),
  ).toEqual({ action: "ignore" });

  expect(
    resolveGuardedLinkNavigation({
      ...baseCheck,
      rawHref: "/",
      metaKey: true,
      inFlightPaths: new Set(["/"]),
    }),
  ).toEqual({ action: "ignore" });

  expect(
    resolveGuardedLinkNavigation({
      ...baseCheck,
      rawHref: "https://example.com/",
      inFlightPaths: new Set(),
    }),
  ).toEqual({ action: "ignore" });
});
