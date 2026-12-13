import { NextRequest, NextResponse } from "next/server";
import { api, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const plan = typeof payload?.plan === "string" ? payload.plan : "";
  if (plan !== "pro" && plan !== "business") {
    return NextResponse.json({ error: "plan must be pro or business" }, { status: 422 });
  }
  const upstream = await api("/v1/billing/checkout", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      plan,
      success_path: "/billing/success",
      cancel_path: "/billing/cancel",
    }),
  }).catch(() => null);
  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    return NextResponse.json(
      { error: typeof body.detail === "string" ? body.detail : `checkout failed (${upstream.status})` },
      { status: upstream.status },
    );
  }
  return NextResponse.json(body);
}
