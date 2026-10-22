import { NextRequest, NextResponse } from "next/server";
import { apiUrl } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const key = (await req.json().catch(() => null))?.api_key;
  if (typeof key !== "string" || !/^[A-Za-z0-9_-]{8,128}$/.test(key)) {
    return NextResponse.json({ error: "invalid API key" }, { status: 400 });
  }
  const check = await fetch(apiUrl("/v1/jobs?limit=1"), {
    headers: { Authorization: `Bearer ${key}` },
    cache: "no-store",
  }).catch(() => null);
  if (!check) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  if (check.status === 401) return NextResponse.json({ error: "API key not recognised" }, { status: 401 });
  if (!check.ok) return NextResponse.json({ error: `API error ${check.status}` }, { status: 502 });
  const res = NextResponse.json({ ok: true });
  res.cookies.set("vs_key", key, {
    httpOnly: true,
    sameSite: "strict",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: 60 * 60 * 24 * 7,
  });
  return res;
}

export async function DELETE(): Promise<NextResponse> {
  const res = NextResponse.json({ ok: true });
  res.cookies.delete("vs_key");
  return res;
}
