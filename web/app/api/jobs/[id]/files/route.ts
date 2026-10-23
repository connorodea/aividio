import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";
import { localizeMediaLinks } from "@/lib/media";
import { publicUrl } from "@/lib/publicUrl";

export const dynamic = "force-dynamic";

export async function GET(req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid job id" }, { status: 400 });
  const res = await api(`/v1/jobs/${id}/files`);
  const body = await res.text();
  if (res.ok) {
    try {
      const data = JSON.parse(body) as { expires_in?: number; files?: Record<string, string> };
      if (data.files && typeof data.files === "object") {
        const origin = publicUrl(req, "/").origin;
        return NextResponse.json({ ...data, files: localizeMediaLinks(data.files, origin) }, { status: res.status });
      }
    } catch {
      // Not JSON: pass the API's answer through unchanged.
    }
  }
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
