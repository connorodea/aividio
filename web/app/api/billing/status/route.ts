import { NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const upstream = await api("/v1/billing/status").catch(() => null);
  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = await upstream.json().catch(() => ({}));
  return NextResponse.json(body, { status: upstream.status });
}
