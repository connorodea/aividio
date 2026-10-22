import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const res = await api("/v1/jobs?limit=50");
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}

export async function POST(req: NextRequest): Promise<NextResponse> {
  const topic = (await req.json().catch(() => null))?.topic;
  if (typeof topic !== "string" || topic.trim().length < 3 || topic.length > 500) {
    return NextResponse.json({ error: "topic must be 3-500 characters" }, { status: 400 });
  }
  const res = await api("/v1/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ topic: topic.trim() }),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
