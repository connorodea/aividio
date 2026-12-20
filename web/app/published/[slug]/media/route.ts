import { NextRequest } from "next/server";
import { api, apiUrl } from "@/lib/api";

const privateHeaders = { "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow" };

export async function GET(req: NextRequest, { params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params;
  if (!/^[a-f0-9]{32}$/.test(slug)) return new Response(null, { status: 404 });
  const range = req.headers.get("Range");
  const captions = req.nextUrl.searchParams.get("captions") === "1" ? "?captions=true" : "";
  const shared = req.nextUrl.searchParams.get("shared") === "1";
  const root = `/v1/studio/${shared ? "shared" : "published"}/${slug}`;
  const revision = req.nextUrl.searchParams.get("revision");
  const ticket = req.nextUrl.searchParams.get("ticket");
  // A stable revision keeps the player mounted. Legacy ticket URLs still expire normally.
  let path: string;
  if (revision !== null) {
    const valid = shared ? /^[a-f0-9]{64}$/ : /^[a-f0-9]{32}$/;
    if (ticket !== null || !valid.test(revision)) return new Response(null, { status: 400, headers: privateHeaders });
    path = `${root}/playback/${revision}${captions}`;
  } else {
    if (!ticket || !/^[A-Za-z0-9_-]{1,512}\.[A-Za-z0-9_-]{43}$/.test(ticket)) {
      return new Response(null, { status: 400, headers: privateHeaders });
    }
    path = `${root}/media/${ticket}${captions}`;
  }
  const init = { headers: range ? new Headers({ Range: range }) : undefined };
  const res = shared ? await fetch(apiUrl(path), { ...init, cache: "no-store" }) : await api(path, init);
  const headers = new Headers(privateHeaders);
  for (const key of ["content-type", "content-length", "content-range", "accept-ranges", "etag"]) {
    const value = res.headers.get(key);
    if (value) headers.set(key, value);
  }
  return new Response(res.body, { status: res.status, headers });
}
