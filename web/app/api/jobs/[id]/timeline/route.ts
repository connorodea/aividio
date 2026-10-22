import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";

export const dynamic = "force-dynamic";

type FilesBody = { files?: Record<string, string> };

export async function GET(_req: NextRequest, ctx: { params: Promise<{ id: string }> }): Promise<NextResponse> {
  const { id } = await ctx.params;
  if (!isJobId(id)) return NextResponse.json({ error: "invalid job id" }, { status: 400 });

  const filesRes = await api(`/v1/jobs/${id}/files`);
  if (!filesRes.ok) {
    return NextResponse.json(
      { error: "could not fetch job files", status: filesRes.status },
      { status: filesRes.status },
    );
  }
  const links = (await filesRes.json()) as FilesBody;
  const timelineUrl = links.files?.["timeline.json"];
  if (!timelineUrl) return NextResponse.json({ error: "timeline.json not available" }, { status: 404 });

  const timelineRes = await fetch(timelineUrl, { cache: "no-store" });
  if (!timelineRes.ok) {
    return NextResponse.json(
      { error: "could not fetch timeline", status: timelineRes.status },
      { status: 502 },
    );
  }
  const timeline = await timelineRes.json();
  return NextResponse.json(timeline);
}
