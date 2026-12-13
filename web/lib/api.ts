import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";
import {
  KEY_COOKIE,
  SESSION_COOKIE,
  SESSION_COOKIE_DEFAULT_MAX_AGE,
  WEB_ORIGIN,
  apiUrl,
  applyAuthHeaders,
  checkSameOriginRequest,
  extractSessionCookie,
  forwardedIpHeaders,
  isJobId,
} from "./authSecurity";
import type { ExtractedSessionCookie } from "./authSecurity";

export {
  KEY_COOKIE,
  SESSION_COOKIE,
  SESSION_COOKIE_DEFAULT_MAX_AGE,
  WEB_ORIGIN,
  apiUrl,
  applyAuthHeaders,
  checkSameOriginRequest,
  extractSessionCookie,
  forwardedIpHeaders,
  isJobId,
};
export type { ExtractedSessionCookie };

/** Enforce same-origin + optional JSON Content-Type on Next.js Route Handlers. */
export function verifySameOriginRequest(
  req: NextRequest,
  opts?: { requireJson?: boolean; requireOriginHeader?: boolean },
): NextResponse | null {
  const rejection = checkSameOriginRequest(req, opts);
  if (!rejection) return null;
  return NextResponse.json({ error: rejection.error }, { status: rejection.status });
}

/** Forward a request to the Python API with the bearer key or session cookie. */
export async function api(path: string, init?: RequestInit): Promise<Response> {
  const jar = await cookies();
  const key = jar.get(KEY_COOKIE)?.value;
  const session = jar.get(SESSION_COOKIE)?.value;
  const headers = new Headers(init?.headers);
  applyAuthHeaders(headers, key, session);
  return fetch(apiUrl(path), { ...init, headers, cache: "no-store" });
}
