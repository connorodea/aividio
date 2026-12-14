import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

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

  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return NextResponse.json({ error: "body must be a JSON object" }, { status: 400 });
  }

  const raw = body as Record<string, unknown>;
  if (raw.deleted_word_indices !== undefined) {
    if (
      !Array.isArray(raw.deleted_word_indices) ||
      raw.deleted_word_indices.some((n) => typeof n !== "number" || !Number.isInteger(n) || n < 0)
    ) {
      return NextResponse.json(
        { error: "deleted_word_indices must be an array of non-negative integers" },
        { status: 400 },
      );
    }
  }

  const res = await api(`/v1/jobs/${id}/transcript/cuts`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  return new NextResponse(text, {
    status: res.status,
    headers: { "Content-Type": res.headers.get("content-type") ?? "application/json" },
  });
}
