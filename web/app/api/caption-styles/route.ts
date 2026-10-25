import { NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const res = await api("/v1/caption-styles");
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
