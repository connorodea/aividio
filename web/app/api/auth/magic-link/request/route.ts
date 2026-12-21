import { NextRequest, NextResponse } from "next/server";
import { apiUrl, forwardedIpHeaders, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const email = typeof payload?.email === "string" ? payload.email.trim() : "";
  if (!email) {
    return NextResponse.json({ error: "email is required" }, { status: 400 });
  }

  const upstream = await fetch(apiUrl("/v1/auth/magic-link/request"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
    body: JSON.stringify({ email }),
    cache: "no-store",
  }).catch(() => null);

  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    return NextResponse.json(
      { error: typeof body.detail === "string" ? body.detail : `request failed (${upstream.status})` },
      { status: upstream.status },
    );
  }
  return NextResponse.json(body, { status: upstream.status });
}
