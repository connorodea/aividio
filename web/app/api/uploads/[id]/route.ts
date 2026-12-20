import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

type Ctx = { params: Promise<{ id: string }> };
const MAX_CHUNK = 4 * 1024 * 1024;

function json(body: string, res: Response, extra: Record<string, string> = {}): NextResponse {
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json", ...extra } });
}

export async function GET(_req: NextRequest, ctx: Ctx): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid upload id" }, { status: 400 });
  const res = await api(`/v1/uploads/${id}`);
  return json(await res.text(), res);
}

/** One chunk: raw bytes at Upload-Offset. A 409 passes the server's expected offset back for resuming. */
export async function PATCH(req: NextRequest, ctx: Ctx): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid upload id" }, { status: 400 });
  const offset = req.headers.get("upload-offset") ?? "";
  if (!/^\d{1,15}$/.test(offset)) return NextResponse.json({ error: "Upload-Offset header is required" }, { status: 400 });
  const data = await req.arrayBuffer();
  if (data.byteLength === 0 || data.byteLength > MAX_CHUNK) {
    return NextResponse.json({ error: `chunks must be 1-${MAX_CHUNK} bytes` }, { status: 413 });
  }
  const res = await api(`/v1/uploads/${id}`, {
    method: "PATCH",
    headers: { "Upload-Offset": offset, "Content-Type": "application/octet-stream" },
    body: data,
  });
  const expected = res.headers.get("upload-offset");
  return json(await res.text(), res, expected ? { "Upload-Offset": expected } : {});
}

export async function DELETE(_req: NextRequest, ctx: Ctx): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid upload id" }, { status: 400 });
  const res = await api(`/v1/uploads/${id}`, { method: "DELETE" });
  return json(await res.text(), res);
}
