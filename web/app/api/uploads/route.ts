import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

/** Start a chunked upload. Size and type are checked again by the API against the plan. */
export async function POST(req: NextRequest): Promise<NextResponse> {
  const input = await req.json().catch(() => null);
  const filename = input?.filename;
  const size = input?.size_bytes;
  if (typeof filename !== "string" || !filename || filename.length > 255) {
    return NextResponse.json({ error: "filename is required" }, { status: 400 });
  }
  if (typeof size !== "number" || !Number.isSafeInteger(size) || size <= 0) {
    return NextResponse.json({ error: "size_bytes must be a positive integer" }, { status: 400 });
  }
  const contentType = typeof input?.content_type === "string" ? input.content_type.slice(0, 100) : null;
  const res = await api("/v1/uploads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename, size_bytes: size, content_type: contentType }),
  });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
