import { NextRequest, NextResponse } from "next/server";

const PUBLIC = ["/login", "/logout", "/api/auth"];

export function proxy(req: NextRequest): NextResponse {
  const { pathname } = req.nextUrl;
  if (PUBLIC.some((p) => pathname === p || pathname.startsWith(`${p}/`))) return NextResponse.next();
  if (!req.cookies.get("vs_key")?.value) {
    // Relative Location: behind nginx, req.nextUrl carries the server's bind address, not the public host.
    return new NextResponse(null, { status: 307, headers: { Location: "/login" } });
  }
  return NextResponse.next();
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"] };
