import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

/** Save the edited title and script: PATCH /v1/drafts/{id}. */
export async function PATCH(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid draft id" }, { status: 400 });
  const input = await req.json().catch(() => null);
  if (input === null || typeof input !== "object") return NextResponse.json({ error: "invalid JSON body" }, { status: 400 });
  const res = await api(`/v1/drafts/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: input.title, script: input.script }),
  });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
