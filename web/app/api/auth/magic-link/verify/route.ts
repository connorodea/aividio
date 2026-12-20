import { NextRequest, NextResponse } from "next/server";
import {
  KEY_COOKIE,
  SESSION_COOKIE,
  apiUrl,
  extractSessionCookie,
  forwardedIpHeaders,
  verifySameOriginRequest,
} from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const token = typeof payload?.token === "string" ? payload.token.trim() : "";
  if (token.length < 16) {
    return NextResponse.json({ error: "invalid or expired sign-in link" }, { status: 400 });
  }

  const upstream = await fetch(apiUrl("/v1/auth/magic-link/verify"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
    body: JSON.stringify({ token }),
    cache: "no-store",
  }).catch(() => null);

  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    return NextResponse.json(
      { error: typeof body.detail === "string" ? body.detail : "invalid or expired sign-in link" },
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
