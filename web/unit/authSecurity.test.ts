import { expect, test } from "@playwright/test";
import {
  SESSION_COOKIE,
  SESSION_COOKIE_DEFAULT_MAX_AGE,
  WEB_ORIGIN,
  applyAuthHeaders,
  checkSameOriginRequest,
  classifyBillingGateResponse,
  extractSessionCookie,
} from "../lib/authSecurity";

test("extractSessionCookie follows upstream Max-Age instead of a fixed value", () => {
  const res = new Response(null, {
    headers: {
      "set-cookie": `${SESSION_COOKIE}=vss_abc123; HttpOnly; Max-Age=3600; Path=/; SameSite=lax`,
    },
  });
  expect(extractSessionCookie(res)).toEqual({ value: "vss_abc123", maxAge: 3600 });

  const fallbackRes = new Response(null, {
    headers: { "set-cookie": `${SESSION_COOKIE}=vss_noage; HttpOnly; Path=/` },
  });
  expect(extractSessionCookie(fallbackRes)).toEqual({
    value: "vss_noage",
    maxAge: SESSION_COOKIE_DEFAULT_MAX_AGE,
  });
});

test("checkSameOriginRequest enforces JSON Content-Type and same-origin headers", () => {
  const makeReq = (headers: Record<string, string>) => ({
    headers: new Headers({ host: "studio.aividio.com", "x-forwarded-proto": "https", ...headers }),
    nextUrl: { origin: "https://studio.aividio.com", protocol: "https:" },
  });

  // Cross-site HTML form POST (wrong Content-Type) -> 415
  expect(
    checkSameOriginRequest(
      makeReq({
        "content-type": "application/x-www-form-urlencoded",
        origin: "https://studio.aividio.com",
      }),
      { requireJson: true },
    )?.status,
  ).toBe(415);

  // Missing Origin and Sec-Fetch-Site -> 403
  expect(
    checkSameOriginRequest(makeReq({ "content-type": "application/json" }), { requireJson: true })?.status,
  ).toBe(403);

  // Cross-site Origin -> 403
  expect(
    checkSameOriginRequest(
      makeReq({
        "content-type": "application/json",
        origin: "https://evil.example",
      }),
      { requireJson: true },
    )?.status,
  ).toBe(403);

  // Same-site sibling subdomain -> 403
  expect(
    checkSameOriginRequest(
      makeReq({
        "content-type": "application/json",
        origin: "https://studio.aividio.com",
        "sec-fetch-site": "same-site",
      }),
      { requireJson: true },
    )?.status,
  ).toBe(403);

  // Matching Origin + JSON -> allowed (null)
  expect(
    checkSameOriginRequest(
      makeReq({
        "content-type": "application/json; charset=utf-8",
        origin: "https://studio.aividio.com",
        "sec-fetch-site": "same-origin",
      }),
      { requireJson: true },
    ),
  ).toBeNull();
});

test("applyAuthHeaders attaches same-origin headers when forwarding vs_session", () => {
  const headers = new Headers();
  applyAuthHeaders(headers, undefined, "vss_tok");
  expect(headers.get("cookie")).toBe(`${SESSION_COOKIE}=vss_tok`);
  expect(headers.get("origin")).toBe(WEB_ORIGIN);
  expect(headers.get("sec-fetch-site")).toBe("same-origin");
});

test("classifyBillingGateResponse maps 5xx and network errors to unreachable (fail closed)", () => {
  expect(classifyBillingGateResponse(500, null)).toBe("unreachable");
  expect(classifyBillingGateResponse(503, null)).toBe("unreachable");
  expect(classifyBillingGateResponse(null, null)).toBe("unreachable");
  expect(classifyBillingGateResponse(401, null)).toBe("unauthenticated");
  expect(classifyBillingGateResponse(200, { active: false })).toBe("unpaid");
  expect(classifyBillingGateResponse(200, { active: true })).toBe("ok");
});
