import { NextRequest, NextResponse } from "next/server";
import { KEY_COOKIE, SESSION_COOKIE, WEB_ORIGIN, apiUrl, verifySameOriginRequest } from "@/lib/api";
import { publicUrl } from "@/lib/publicUrl";

export const dynamic = "force-dynamic";

// POST only: a GET logout is triggered by link prefetching and would sign users out silently.
export async function POST(req: NextRequest): Promise<NextResponse> {
  const session = req.cookies.get(SESSION_COOKIE)?.value;
  const denied = verifySameOriginRequest(req, { requireOriginHeader: Boolean(session) });
  if (denied) return denied;

  if (session) {
    await fetch(apiUrl("/v1/auth/logout"), {
      method: "POST",
      headers: {
        Cookie: `${SESSION_COOKIE}=${session}`,
        Origin: WEB_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
      },
      cache: "no-store",
    }).catch(() => null);
  }
  const res = NextResponse.redirect(publicUrl(req, "/login"), 303);
  res.cookies.delete(KEY_COOKIE);
  res.cookies.delete(SESSION_COOKIE);
  return res;
}
