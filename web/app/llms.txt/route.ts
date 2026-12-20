import { NextResponse } from "next/server";
import { apiUrl } from "@/lib/api";

export const dynamic = "force-dynamic";

/** nginx sends only /v1 to the API, so agents read /llms.txt here. Public: proxy.ts lists it. */
export async function GET(): Promise<NextResponse> {
  const res = await fetch(apiUrl("/llms.txt"), { cache: "no-store" }).catch(() => null);
  if (!res) return new NextResponse("Video Studio API is unavailable\n", { status: 503 });
  return new NextResponse(await res.text(), {
    status: res.status,
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
}
