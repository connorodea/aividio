import { NextRequest, NextResponse } from "next/server";
import { api, isJobId, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(_req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid id" }, { status: 400 });
  const res = await api(`/v1/templates/from-url/${id}`);
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}

export async function PATCH(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const rejection = verifySameOriginRequest(req, { requireJson: true });
  if (rejection) return rejection;
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid id" }, { status: 400 });
  const input = await req.json().catch(() => null);
  if (!input || typeof input !== "object") {
    return NextResponse.json({ error: "invalid JSON body" }, { status: 400 });
  }
  const res = await api(`/v1/templates/from-url/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}

export async function DELETE(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const rejection = verifySameOriginRequest(req);
  if (rejection) return rejection;
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid id" }, { status: 400 });
  const res = await api(`/v1/templates/from-url/${id}`, { method: "DELETE" });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
