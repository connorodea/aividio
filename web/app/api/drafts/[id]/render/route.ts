import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

/** Start the draft's job: POST /v1/drafts/{id}/render. The API checks the options. */
export async function POST(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid draft id" }, { status: 400 });
  const input = await req.json().catch(() => null);
  if (input === null || typeof input !== "object") return NextResponse.json({ error: "invalid JSON body" }, { status: 400 });
  const res = await api(`/v1/drafts/${id}/render`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
