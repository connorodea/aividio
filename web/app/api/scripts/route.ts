import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

/** The narration for a topic (or the user's script), without starting a job: POST /v1/scripts. */
export async function POST(req: NextRequest): Promise<NextResponse> {
  const input = await req.json().catch(() => null);
  const topic = input?.topic;
  if (typeof topic !== "string" || topic.trim().length < 3 || topic.length > 500) {
    return NextResponse.json({ error: "topic must be 3-500 characters" }, { status: 400 });
  }
  const body: Record<string, unknown> = { topic: topic.trim() };
  if (input?.script != null) {
    if (typeof input.script !== "string" || input.script.trim().length < 20 || input.script.length > 5000) {
      return NextResponse.json({ error: "script must be 20-5000 characters" }, { status: 400 });
    }
    body.script = input.script.trim();
  }
  const res = await api("/v1/scripts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
