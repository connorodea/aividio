import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(_req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid job id" }, { status: 400 });
  const res = await api(`/v1/jobs/${id}/purge`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ confirm_downloaded: true }),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
