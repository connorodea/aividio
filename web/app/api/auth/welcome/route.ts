import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";
import {
  KEY_COOKIE,
  SESSION_COOKIE,
  apiUrl,
  applyAuthHeaders,
  extractSessionCookie,
  forwardedIpHeaders,
  verifySameOriginRequest,
} from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const checkoutId = typeof payload?.checkout_id === "string" ? payload.checkout_id.trim() : "";
  if (checkoutId.length < 4 || checkoutId.length > 256) {
    return NextResponse.json({ error: "valid checkout_id is required" }, { status: 400 });
  }

  const jar = await cookies();
  const headers = new Headers({
    "Content-Type": "application/json",
    ...forwardedIpHeaders(req),
  });
  const existingSession = jar.get(SESSION_COOKIE)?.value;
  if (existingSession) {
    applyAuthHeaders(headers, undefined, existingSession);
  }

  const upstream = await fetch(apiUrl("/v1/auth/welcome/exchange"), {
    method: "POST",
    headers,
    body: JSON.stringify({ checkout_id: checkoutId }),
    cache: "no-store",
  }).catch(() => null);

  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    return NextResponse.json(
      { error: typeof body.detail === "string" ? body.detail : `could not confirm checkout (${upstream.status})` },
      { status: upstream.status },
    );
  }

  const res = NextResponse.json({ ok: true, ...body });
  const sessionCookie = extractSessionCookie(upstream);
  if (sessionCookie) {
    res.cookies.set(SESSION_COOKIE, sessionCookie.value, {
      httpOnly: true,
      sameSite: "lax",
      secure: process.env.NODE_ENV === "production",
      path: "/",
      maxAge: sessionCookie.maxAge,
    });
  }
  res.cookies.delete(KEY_COOKIE);
  return res;
}
