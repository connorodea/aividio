import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid id" }, { status: 400 });
  const kind = req.nextUrl.searchParams.get("kind") === "mp4" ? "sample.mp4" : "preview.png";
  const res = await api(`/v1/templates/from-url/${id}/${kind}`);
  if (!res.ok) {
    const body = await res.text();
    return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
  }
  const bytes = await res.arrayBuffer();
  return new NextResponse(bytes, {
    status: 200,
    headers: {
      "Content-Type": kind === "sample.mp4" ? "video/mp4" : "image/png",
      "Cache-Control": "no-store",
    },
  });
}
