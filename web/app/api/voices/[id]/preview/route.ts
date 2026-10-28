import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";
import { VOICE_ID } from "@/lib/voices";

export const dynamic = "force-dynamic";

/** The voice's short preview WAV, fetched with the signed-in key (the API renders it once, then caches it). */
export async function GET(_req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!VOICE_ID.test(id)) return NextResponse.json({ error: "invalid voice id" }, { status: 400 });
  const res = await api(`/v1/voices/${id}/preview`);
  if (!res.ok) {
    return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
  }
  return new NextResponse(res.body, {
    status: 200,
    headers: { "Content-Type": "audio/wav", "Cache-Control": "private, max-age=86400" },
  });
}
