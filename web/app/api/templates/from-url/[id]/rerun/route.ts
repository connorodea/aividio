import { NextRequest, NextResponse } from "next/server";
import { api, isJobId, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const rejection = verifySameOriginRequest(req, { requireJson: true });
  if (rejection) return rejection;
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid id" }, { status: 400 });
  const input = await req.json().catch(() => ({}));
  const res = await api(`/v1/templates/from-url/${id}/rerun`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input ?? { from_stage: "fetch" }),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
