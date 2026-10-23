import { NextRequest, NextResponse } from "next/server";
import { apiUrl } from "@/lib/api";

export const dynamic = "force-dynamic";

const TOKEN = /^[A-Za-z0-9_.-]{16,2048}$/;
const PASS_REQUEST = ["range", "if-none-match", "if-modified-since"];
const PASS_RESPONSE = [
  "content-type",
  "content-length",
  "content-range",
  "accept-ranges",
  "etag",
  "last-modified",
  "cache-control",
  "content-disposition",
];

/**
 * Same-origin pass-through for signed media links. Used only when the API hands out links on a different
 * origin than the dashboard (local development), so the dashboard CSP can stay at media-src 'self'.
 * The signed token is the credential; it is forwarded unchanged to the API's /v1/media endpoint.
 */
export async function GET(req: NextRequest, ctx: { params: Promise<{ token: string }> }): Promise<Response> {
  const { token } = await ctx.params;
  if (!TOKEN.test(token)) return NextResponse.json({ error: "invalid media token" }, { status: 400 });
  const headers = new Headers();
  for (const h of PASS_REQUEST) {
    const v = req.headers.get(h);
    if (v) headers.set(h, v);
  }
  const res = await fetch(apiUrl(`/v1/media/${token}`), { headers, cache: "no-store" }).catch(() => null);
  if (!res) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const out = new Headers();
  for (const h of PASS_RESPONSE) {
    const v = res.headers.get(h);
    if (v) out.set(h, v);
  }
  return new Response(res.body, { status: res.status, headers: out });
}
