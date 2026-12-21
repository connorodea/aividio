import { NextRequest, NextResponse } from "next/server";
import { apiUrl, forwardedIpHeaders, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const email = typeof payload?.email === "string" ? payload.email.trim() : "";
  if (!email) return NextResponse.json({ error: "email is required" }, { status: 400 });
  const upstream = await fetch(apiUrl("/v1/auth/password-reset/request"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
    body: JSON.stringify({ email }),
    cache: "no-store",
  }).catch(() => null);
  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = await upstream.json().catch(() => ({}));
  return NextResponse.json(body, { status: upstream.status });
}

export async function PUT(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const token = typeof payload?.token === "string" ? payload.token.trim() : "";
  const newPassword = typeof payload?.new_password === "string" ? payload.new_password : "";
  if (!token || !newPassword) {
    return NextResponse.json({ error: "token and new_password are required" }, { status: 400 });
  }
  const upstream = await fetch(apiUrl("/v1/auth/password-reset/confirm"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
    body: JSON.stringify({ token, new_password: newPassword }),
    cache: "no-store",
  }).catch(() => null);
  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = await upstream.json().catch(() => ({}));
  return NextResponse.json(body, { status: upstream.status });
}
