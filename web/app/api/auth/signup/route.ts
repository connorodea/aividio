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

function detailMessage(body: unknown, fallback: string): string {
  if (body && typeof body === "object") {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail[0] && typeof detail[0] === "object" && "msg" in detail[0]) {
      return String((detail[0] as { msg: unknown }).msg);
    }
  }
  return fallback;
}

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const email = typeof payload?.email === "string" ? payload.email.trim() : "";
  const password = typeof payload?.password === "string" ? payload.password : "";
  const name = typeof payload?.name === "string" && payload.name.trim() ? payload.name.trim() : undefined;

  if (!email || !password) {
    return NextResponse.json({ error: "email and password are required" }, { status: 400 });
  }

  const upstream = await fetch(apiUrl("/v1/auth/signup"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
    body: JSON.stringify({ email, password, ...(name ? { name } : {}) }),
    cache: "no-store",
  }).catch(() => null);

  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = await upstream.json().catch(() => ({}));
  if (!upstream.ok) {
    return NextResponse.json(
      { error: detailMessage(body, `signup failed (${upstream.status})`) },
      { status: upstream.status },
    );
  }

  const sessionCookie = extractSessionCookie(upstream);
  const res = NextResponse.json(
    { ok: true, ...body, authenticated: Boolean(sessionCookie) },
    { status: upstream.status },
  );
  if (sessionCookie) {
    res.cookies.set(SESSION_COOKIE, sessionCookie.value, {
      httpOnly: true,
      sameSite: "lax",
      secure: process.env.NODE_ENV === "production",
      path: "/",
      maxAge: sessionCookie.maxAge,
    });
    res.cookies.delete(KEY_COOKIE);
  }
  return res;
}
