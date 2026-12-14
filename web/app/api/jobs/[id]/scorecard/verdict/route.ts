import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

const ALLOWED_VERDICTS = new Set(["accepted", "rejected", "pending"]);

export async function POST(
  req: NextRequest,
  ctx: { params: Promise<{ id: string }> },
): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid job id" }, { status: 400 });

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid JSON body" }, { status: 400 });
  }

  const raw = body as { verdict?: unknown; note?: unknown } | null;
  if (!raw || typeof raw.verdict !== "string" || !ALLOWED_VERDICTS.has(raw.verdict)) {
    return NextResponse.json({ error: "verdict must be accepted, rejected, or pending" }, { status: 400 });
  }
  if (raw.note !== undefined && typeof raw.note !== "string") {
    return NextResponse.json({ error: "note must be a string" }, { status: 400 });
  }

  const res = await api(`/v1/jobs/${id}/scorecard/verdict`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ verdict: raw.verdict, note: raw.note ?? "" }),
  });
  const text = await res.text();
  return new NextResponse(text, {
    status: res.status,
    headers: { "Content-Type": res.headers.get("content-type") ?? "application/json" },
  });
}
