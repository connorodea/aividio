import { NextRequest, NextResponse } from "next/server";
import { api, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const res = await api("/v1/templates/from-url?limit=25");
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}

export async function POST(req: NextRequest): Promise<NextResponse> {
  const rejection = verifySameOriginRequest(req, { requireJson: true });
  if (rejection) return rejection;
  const input = await req.json().catch(() => null);
  if (typeof input?.url !== "string" || !input.url.trim()) {
    return NextResponse.json({ error: "provide a video URL" }, { status: 400 });
  }
  const payload: Record<string, unknown> = {
    url: input.url.trim(),
    render_sample: typeof input.render_sample === "boolean" ? input.render_sample : true,
  };
  if (typeof input.name === "string" && input.name.trim()) {
    payload.name = input.name.trim().slice(0, 64);
  }
  const res = await api("/v1/templates/from-url", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
