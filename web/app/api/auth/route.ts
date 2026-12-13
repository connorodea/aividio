import { NextRequest, NextResponse } from "next/server";
import {
  KEY_COOKIE,
  SESSION_COOKIE,
  SESSION_COOKIE_DEFAULT_MAX_AGE,
  apiUrl,
  verifySameOriginRequest,
} from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const key = (await req.json().catch(() => null))?.api_key;
  if (typeof key !== "string" || !/^[A-Za-z0-9_-]{8,128}$/.test(key)) {
    return NextResponse.json({ error: "invalid API key" }, { status: 400 });
  }
  const check = await fetch(apiUrl("/v1/billing/status"), {
    headers: { Authorization: `Bearer ${key}` },
    cache: "no-store",
  }).catch(() => null);
  if (!check) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  if (check.status === 401) return NextResponse.json({ error: "API key not recognised" }, { status: 401 });
  if (!check.ok) return NextResponse.json({ error: `API error ${check.status}` }, { status: 502 });
  const statusBody = (await check.json().catch(() => ({}))) as { active?: boolean; status?: string };
  const res = NextResponse.json({
    ok: true,
    active: statusBody.active !== false,
    status: typeof statusBody.status === "string" ? statusBody.status : "active",
  });
  res.cookies.set(KEY_COOKIE, key, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: SESSION_COOKIE_DEFAULT_MAX_AGE,
  });
  res.cookies.delete(SESSION_COOKIE);
  return res;
}

export async function DELETE(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req);
  if (denied) return denied;

  const res = NextResponse.json({ ok: true });
  res.cookies.delete(KEY_COOKIE);
  res.cookies.delete(SESSION_COOKIE);
  return res;
}
