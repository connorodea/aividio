import { NextRequest, NextResponse } from "next/server";
import { api, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req);
  if (denied) return denied;

  const upstream = await api("/v1/billing/portal", { method: "POST" }).catch(() => null);
  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    return NextResponse.json(
      { error: typeof body.detail === "string" ? body.detail : `portal failed (${upstream.status})` },
      { status: upstream.status },
    );
  }
  return NextResponse.json(body);
}
