import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid job id" }, { status: 400 });

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid JSON body" }, { status: 400 });
  }

  const edits = body as { captions?: unknown };
  if (
    typeof edits !== "object" ||
    edits === null ||
    !Array.isArray(edits.captions) ||
    edits.captions.some(
      (c) =>
        typeof c !== "object" ||
        c === null ||
        typeof (c as { index?: unknown }).index !== "number" ||
        typeof (c as { text?: unknown }).text !== "string",
    )
  ) {
    return NextResponse.json(
      { error: "body must be {captions: [{index, text}]}" },
      { status: 400 },
    );
  }

  const res = await api(`/v1/jobs/${id}/edits`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  return new NextResponse(text, {
    status: res.status,
    headers: { "Content-Type": res.status === 202 ? "application/json" : res.headers.get("content-type") ?? "application/json" },
  });
}
