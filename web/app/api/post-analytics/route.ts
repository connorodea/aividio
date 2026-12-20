import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

const PLATFORMS = new Set(["youtube", "tiktok", "instagram"]);

export async function GET(req: NextRequest): Promise<NextResponse> {
  const rawDays = req.nextUrl.searchParams.get("days") ?? "30";
  const days = Number(rawDays);
  if (!Number.isInteger(days) || days < 1 || days > 365) {
    return NextResponse.json({ error: "days must be an integer between 1 and 365" }, { status: 400 });
  }
  const params = new URLSearchParams({ days: String(days) });
  const platform = req.nextUrl.searchParams.get("platform");
  if (platform !== null) {
    if (!PLATFORMS.has(platform)) {
      return NextResponse.json({ error: "platform must be youtube, tiktok, or instagram" }, { status: 400 });
    }
    params.set("platform", platform);
  }

  const res = await api(`/v1/analytics/posts?${params.toString()}`);
  const text = await res.text();
  return new NextResponse(text, {
    status: res.status,
    headers: { "Content-Type": res.headers.get("content-type") ?? "application/json" },
  });
}
