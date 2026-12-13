const API_URL = process.env.VS_API_URL ?? "http://localhost:8080";
export const WEB_ORIGIN = (
  process.env.VS_STUDIO_WEB_ORIGIN ??
  process.env.VS_PUBLIC_BASE_URL ??
  "http://localhost:3100"
).replace(/\/+$/, "");

function parsePositiveInt(raw: string | undefined, fallback: number): number {
  if (!raw) return fallback;
  const n = Number.parseInt(raw, 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

export const KEY_COOKIE = "vs_key";
export const SESSION_COOKIE = "vs_session";
export const SESSION_COOKIE_DEFAULT_MAX_AGE = parsePositiveInt(
  process.env.VS_AUTH_SESSION_TTL_S,
  60 * 60 * 24 * 7,
);

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Job ids are interpolated into API paths, so only canonical UUIDs are accepted. */
export function isJobId(id: string): boolean {
  return UUID.test(id);
}

/** Build upstream auth headers from whichever credential cookie is present. */
export function applyAuthHeaders(
  headers: Headers,
  key: string | undefined,
  session: string | undefined,
): void {
  if (key) {
    headers.set("Authorization", `Bearer ${key}`);
  } else if (session) {
    headers.set("Cookie", `${SESSION_COOKIE}=${session}`);
    if (!headers.has("Origin")) headers.set("Origin", WEB_ORIGIN);
    if (!headers.has("Sec-Fetch-Site")) headers.set("Sec-Fetch-Site", "same-origin");
  }
}

export interface ExtractedSessionCookie {
  value: string;
  maxAge: number;
}

/** Extract `vs_session` value and Max-Age from an upstream FastAPI Set-Cookie header. */
export function extractSessionCookie(res: Response): ExtractedSessionCookie | null {
  const raw = res.headers.get("set-cookie");
  if (!raw) return null;
  const match = /(?:^|,\s*)vs_session=([^;,\s]+)/.exec(raw);
  if (!match) return null;
  const tail = raw.slice(match.index);
  const maxAgeMatch = /;\s*Max-Age=(\d+)/i.exec(tail);
  const parsed = maxAgeMatch ? Number.parseInt(maxAgeMatch[1], 10) : Number.NaN;
  const maxAge = Number.isFinite(parsed) && parsed > 0 ? parsed : SESSION_COOKIE_DEFAULT_MAX_AGE;
  return { value: match[1], maxAge };
}

export interface RequestLike {
  headers: Headers;
  nextUrl: { origin: string; protocol: string };
}

/** Forward client IP headers to the Python API so per-IP auth rate limits track real callers. */
export function forwardedIpHeaders(req: Pick<RequestLike, "headers">): Record<string, string> {
  const out: Record<string, string> = {};
  const xff = req.headers.get("x-forwarded-for");
  if (xff) out["X-Forwarded-For"] = xff;
  const xri = req.headers.get("x-real-ip");
  if (xri) out["X-Real-IP"] = xri;
  return out;
}

export interface SameOriginRejection {
  status: number;
  error: string;
}

function expectedPublicOrigin(req: RequestLike): string {
  const host = req.headers.get("x-forwarded-host") ?? req.headers.get("host");
  if (!host) return req.nextUrl.origin.replace(/\/+$/, "");
  const proto = req.headers.get("x-forwarded-proto") ?? (req.nextUrl.protocol.replace(":", "") || "http");
  try {
    return new URL("/", `${proto}://${host}`).origin.replace(/\/+$/, "");
  } catch {
    return req.nextUrl.origin.replace(/\/+$/, "");
  }
}

/**
 * Pure CSRF check for browser-facing Route Handlers:
 * - optionally require `Content-Type: application/json` (blocks cross-site HTML form POSTs)
 * - validate `Origin` against the request's public origin and `Sec-Fetch-Site: same-origin`
 */
export function checkSameOriginRequest(
  req: RequestLike,
  opts?: { requireJson?: boolean; requireOriginHeader?: boolean },
): SameOriginRejection | null {
  if (opts?.requireJson) {
    const contentType = (req.headers.get("content-type") ?? "").split(";", 1)[0].trim().toLowerCase();
    if (contentType !== "application/json") {
      return { status: 415, error: "Content-Type must be application/json" };
    }
  }

  const expectedOrigin = expectedPublicOrigin(req);
  const fallbackOrigin = req.nextUrl.origin.replace(/\/+$/, "");
  const origin = (req.headers.get("origin") ?? "").trim().replace(/\/+$/, "");
  const secFetchSite = (req.headers.get("sec-fetch-site") ?? "").trim().toLowerCase();

  if (origin) {
    if (origin !== expectedOrigin && origin !== fallbackOrigin) {
      return { status: 403, error: "cross-site request blocked" };
    }
    if (secFetchSite && secFetchSite !== "same-origin") {
      return { status: 403, error: "cross-site request blocked" };
    }
    return null;
  }

  if (secFetchSite) {
    if (secFetchSite !== "same-origin") {
      return { status: 403, error: "cross-site request blocked" };
    }
    return null;
  }

  if (opts?.requireOriginHeader !== false) {
    return { status: 403, error: "missing same-origin header" };
  }
  return null;
}

export type BillingGateStatus = "ok" | "unauthenticated" | "unpaid" | "unreachable";

/** Classify the response of `GET /v1/billing/status` (5xx / network errors fail closed as `unreachable`). */
export function classifyBillingGateResponse(
  status: number | null,
  body: { active?: boolean } | null,
): BillingGateStatus {
  if (status === null) return "unreachable";
  if (status === 401) return "unauthenticated";
  if (status < 200 || status >= 300) return "unreachable";
  if (body && body.active === false) return "unpaid";
  return "ok";
}

export function apiUrl(path: string): string {
  return `${API_URL}${path}`;
}
