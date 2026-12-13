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
  const email = typeof payload?.email === "string" ? payload.email.trim() : "";
  const password = typeof payload?.password === "string" ? payload.password : "";
  if (!email || !password) {
    return NextResponse.json({ error: "email and password are required" }, { status: 400 });
  }

  const upstream = await fetch(apiUrl("/v1/auth/login"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
    body: JSON.stringify({ email, password }),
    cache: "no-store",
  }).catch(() => null);

  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    const msg = typeof body.detail === "string" ? body.detail : "invalid email or password";
    return NextResponse.json({ error: msg }, { status: upstream.status });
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
