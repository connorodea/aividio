import type { NextRequest } from "next/server";

/**
 * The public origin the browser used. Behind nginx the standalone server only sees its bind address
 * (0.0.0.0:3000), so redirects must be built from the forwarded host and protocol instead of req.url.
 */
export function publicUrl(req: NextRequest, path: string): URL {
  const host = req.headers.get("x-forwarded-host") ?? req.headers.get("host") ?? "localhost";
  const proto = req.headers.get("x-forwarded-proto") ?? (req.nextUrl.protocol.replace(":", "") || "http");
  return new URL(path, `${proto}://${host}`);
}
