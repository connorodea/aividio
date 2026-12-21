import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

/** Write a script to review before rendering: POST /v1/drafts. */
export async function POST(req: NextRequest): Promise<NextResponse> {
  const input = await req.json().catch(() => null);
  if (typeof input?.topic !== "string" || input.topic.trim().length < 3 || input.topic.length > 500) {
    return NextResponse.json({ error: "topic must be 3-500 characters" }, { status: 400 });
  }
  const res = await api("/v1/drafts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ topic: input.topic.trim(), ...(typeof input.style === "string" ? { style: input.style } : {}) }),
  });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
