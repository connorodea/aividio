import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

// POST only: a GET logout is triggered by link prefetching and would sign users out silently.
// The Location is relative: behind nginx the standalone server sees its bind address (0.0.0.0:3000) as the host.
export async function POST(): Promise<NextResponse> {
  const res = new NextResponse(null, { status: 303, headers: { Location: "/login" } });
  res.cookies.delete("vs_key");
  return res;
}
