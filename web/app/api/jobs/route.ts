import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const res = await api("/v1/jobs?limit=50");
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}

export async function POST(req: NextRequest): Promise<NextResponse> {
  const input = await req.json().catch(() => null);
  const topic = input?.topic;
  const template = typeof input?.template === "string" ? input.template : "bold";
  if (typeof topic !== "string" || topic.trim().length < 3 || topic.length > 500) {
    return NextResponse.json({ error: "topic must be 3-500 characters" }, { status: 400 });
  }
  if (!/^[a-z0-9-]{1,32}$/.test(template)) {
    return NextResponse.json({ error: "invalid template" }, { status: 400 });
  }
  const res = await api("/v1/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ topic: topic.trim(), template }),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
