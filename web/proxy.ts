import { NextRequest, NextResponse } from "next/server";
import {
  KEY_COOKIE,
  SESSION_COOKIE,
  apiUrl,
  applyAuthHeaders,
  classifyBillingGateResponse,
  isJobId,
} from "@/lib/authSecurity";
import type { BillingGateStatus } from "@/lib/authSecurity";
import { projectFolderCursor } from "@/lib/projectFolderCursor";
import { projectLoginReturn } from "@/lib/projectLoginReturn";
import { publicUrl } from "@/lib/publicUrl";

const PUBLIC = [
  "/login",
  "/signup",
  "/logout",
  "/pricing",
  "/welcome",
  "/auth/magic",
  "/billing",
  "/api/auth",
  "/api/billing",
  "/help",
  "/icon.svg",
  "/caption-styles",
  "/llms.txt",
];

const JOB_PAGE = /^\/jobs\/([^/]+)$/;

async function fetchBillingGate(
  key: string | undefined,
  session: string | undefined,
): Promise<BillingGateStatus> {
  const headers = new Headers();
  applyAuthHeaders(headers, key, session);
  try {
    const res = await fetch(apiUrl("/v1/billing/status"), { headers, cache: "no-store" });
    if (!res.ok) return classifyBillingGateResponse(res.status, null);
    const body = (await res.json().catch(() => null)) as { active?: boolean } | null;
    return classifyBillingGateResponse(res.status, body);
  } catch {
    return classifyBillingGateResponse(null, null);
  }
}

/**
 * The (app) loading.tsx files flush the response before the page runs, so notFound() in the page
 * can only change the text, never the status. Answer the first load of an unknown job here.
 * Client-side navigation (rsc header) is left alone: it has no status to get right.
 */
async function missingJob(req: NextRequest, key: string | undefined, session: string | undefined): Promise<boolean> {
  const match = JOB_PAGE.exec(req.nextUrl.pathname);
  if (!match || req.method !== "GET" || req.headers.has("rsc")) return false;
  if (!isJobId(match[1])) return true;
  const headers = new Headers();
  applyAuthHeaders(headers, key, session);
  try {
    const res = await fetch(apiUrl(`/v1/jobs/${match[1]}`), { headers, cache: "no-store" });
    return res.status === 404;
  } catch {
    return false; // API down: let the page show its own error.
  }
}

function loginRedirect(req: NextRequest, pathname: string): NextResponse {
  const login = publicUrl(req, "/login");
  const asset = /^\/library\/([^/]+)$/.exec(pathname)?.[1];
  if (asset && isJobId(asset)) login.searchParams.set("asset", asset);
  const folder = /^\/library\/folders\/([^/]+)$/.exec(pathname)?.[1];
  if (folder && isJobId(folder)) login.searchParams.set("folder", folder);
  const projectFolder = /^\/project-folders\/([^/]+)$/.exec(pathname)?.[1];
  if (projectFolder && isJobId(projectFolder)) {
    login.searchParams.set("projectFolder", projectFolder);
    const cursor = projectFolderCursor(req.nextUrl.searchParams.getAll("cursor"));
    if (cursor) login.searchParams.set("cursor", cursor);
  }
  const project = /^\/projects\/([^/]+)$/.exec(pathname)?.[1];
  const projectParams = projectLoginReturn(project ?? null, req.nextUrl.searchParams);
  if (projectParams) login.search = projectParams.toString();
  return NextResponse.redirect(login);
}

export async function proxy(req: NextRequest): Promise<NextResponse> {
  const { pathname } = req.nextUrl;
  if (PUBLIC.some((p) => pathname === p || pathname.startsWith(`${p}/`))) return NextResponse.next();
  if (/^\/published\/[a-f0-9]{32}(?:\/media)?$/.test(pathname)) {
    const res = NextResponse.next();
    res.headers.set("Cache-Control", "private, no-store");
    res.headers.set("Referrer-Policy", "no-referrer");
    return res;
  }
  const key = req.cookies.get(KEY_COOKIE)?.value;
  const session = req.cookies.get(SESSION_COOKIE)?.value;
  if (!key && !session) {
    return loginRedirect(req, pathname);
  }
  if (!pathname.startsWith("/api/")) {
    const gate = await fetchBillingGate(key, session);
    if (gate === "unauthenticated") {
      const res = loginRedirect(req, pathname);
      res.cookies.delete(KEY_COOKIE);
      res.cookies.delete(SESSION_COOKIE);
      return res;
    }
    if (gate === "unpaid") {
      return NextResponse.redirect(publicUrl(req, "/pricing"));
    }
    if (gate === "unreachable") {
      // Fail closed on 5xx / network failures so unpaid sessions never bypass the paywall UI gate.
      return new NextResponse(
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"/><title>Billing service unavailable</title></head>" +
          "<body style=\"font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem\">" +
          "<h1>Billing status unavailable</h1>" +
          "<p>We could not verify your subscription status right now. Please try again in a few seconds.</p>" +
          "<p><a href=\"/\">Retry</a> · <a href=\"/pricing\">Pricing</a></p>" +
          "</body></html>",
        {
          status: 503,
          headers: {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
            "Retry-After": "5",
          },
        },
      );
    }
  }
  if (await missingJob(req, key, session)) {
    // Set the status before streaming. The job page renders notFound() at the original URL.
    // Rewriting to another /jobs/:id can send the request back through this same check.
    return NextResponse.next({ status: 404 });
  }
  return NextResponse.next();
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"] };
