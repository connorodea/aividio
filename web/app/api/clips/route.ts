import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(req: NextRequest): Promise<NextResponse> {
  const params = new URLSearchParams();
  const uploadId = req.nextUrl.searchParams.get("upload_id");
  const batchId = req.nextUrl.searchParams.get("batch_id");
  const rawLimit = req.nextUrl.searchParams.get("limit");

  if (uploadId !== null) {
    if (!isJobId(uploadId)) return NextResponse.json({ error: "invalid upload_id" }, { status: 400 });
    params.set("upload_id", uploadId);
  }
  if (batchId !== null) {
    if (!isJobId(batchId)) return NextResponse.json({ error: "invalid batch_id" }, { status: 400 });
    params.set("batch_id", batchId);
  }
  if (rawLimit !== null) {
    const limit = Number(rawLimit);
    if (!Number.isInteger(limit) || limit < 1 || limit > 200) {
      return NextResponse.json({ error: "limit must be an integer between 1 and 200" }, { status: 400 });
    }
    params.set("limit", String(limit));
  }

  const query = params.toString();
  const res = await api(`/v1/clips${query ? `?${query}` : ""}`);
  const text = await res.text();
  return new NextResponse(text, {
    status: res.status,
    headers: { "Content-Type": res.headers.get("content-type") ?? "application/json" },
  });
}
