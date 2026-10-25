import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(_req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid upload id" }, { status: 400 });
  const res = await api(`/v1/uploads/${id}/complete`, { method: "POST" });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
