import { NextRequest, NextResponse } from "next/server";
import { publicUrl } from "@/lib/publicUrl";

export const dynamic = "force-dynamic";

// POST only: a GET logout is triggered by link prefetching and would sign users out silently.
export async function POST(req: NextRequest): Promise<NextResponse> {
  const res = NextResponse.redirect(publicUrl(req, "/login"), 303);
  res.cookies.delete("vs_key");
  return res;
}
