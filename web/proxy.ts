import { NextRequest, NextResponse } from "next/server";
import { publicUrl } from "@/lib/publicUrl";

const PUBLIC = ["/login", "/logout", "/api/auth", "/help", "/icon.svg", "/caption-styles", "/llms.txt"];

export function proxy(req: NextRequest): NextResponse {
  const { pathname } = req.nextUrl;
  if (PUBLIC.some((p) => pathname === p || pathname.startsWith(`${p}/`))) return NextResponse.next();
  if (!req.cookies.get("vs_key")?.value) {
    return NextResponse.redirect(publicUrl(req, "/login"));
  }
  return NextResponse.next();
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"] };
