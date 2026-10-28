import { NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

/** Calls the saved Voicebox's /health and lists its profiles (POST /v1/integrations/voicebox/test). */
export async function POST(): Promise<NextResponse> {
  const res = await api("/v1/integrations/voicebox/test", { method: "POST", signal: AbortSignal.timeout(60_000) });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}
