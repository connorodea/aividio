import { NextRequest, NextResponse } from "next/server";
import { isAllowedAgentPath } from "@/lib/agent";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

type Ctx = { params: Promise<{ path: string[] }> };

/** The dashboard's way to /v1/agent/*. The key stays in the cookie; a message can wait minutes for its answer. */
async function forward(req: NextRequest, ctx: Ctx): Promise<NextResponse> {
  const { path } = await ctx.params;
  if (!isAllowedAgentPath(req.method, path)) return NextResponse.json({ error: "not found" }, { status: 404 });
  try {
    const res = await api(`/v1/agent/${path.join("/")}${req.nextUrl.search}`, {
      method: req.method,
      ...(req.method === "GET" || req.method === "DELETE"
        ? {}
        : { headers: { "Content-Type": "application/json" }, body: await req.text() }),
    });
    return new NextResponse(await res.text(), {
      status: res.status,
      headers: { "Content-Type": "application/json" },
    });
  } catch {
    return NextResponse.json({ error: "could not reach the server" }, { status: 502 });
  }
}

export const GET = forward;
export const POST = forward;
export const PUT = forward;
export const DELETE = forward;
