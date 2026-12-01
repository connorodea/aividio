import { NextRequest, NextResponse } from "next/server";
import { api, isJobId } from "@/lib/api";
import { publicUrl } from "@/lib/publicUrl";

function reply(status: number, body: unknown = {}) {
  return NextResponse.json(body, { status, headers: { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" } });
}

export async function POST(req: NextRequest, context: { params: Promise<{ action: string }> }) {
  const { action } = await context.params;
  if (action !== "preview" && action !== "import") return reply(404);
  if (req.headers.get("origin") !== publicUrl(req, "/").origin || req.headers.get("sec-fetch-site") === "cross-site") {
    return reply(403);
  }
  if (req.headers.get("content-type")?.split(";")[0] !== "application/json") return reply(415);
  const body = await req.json().catch(() => null);
  if (typeof body?.nonce !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(body.nonce)) return reply(400);
  const data: Record<string, string> = { nonce: body.nonce };
  if (action === "import") {
    if (typeof body.drive_id !== "string" || !isJobId(body.drive_id) || typeof body.folder !== "string" || body.folder.length > 200) {
      return reply(400);
    }
    Object.assign(data, { drive_id: body.drive_id, folder: body.folder });
  }
  try {
    const result = await api(`/v1/studio/partner-handoffs/${action}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    if (!result.ok) return reply(result.status);
    const out = await result.json();
    if (action === "preview") return reply(200, { name: out.name, drive_name: out.drive_name, drive_id: out.drive_id });
    return isJobId(out.project_id) ? reply(201, { project_id: out.project_id }) : reply(502);
  } catch {
    return reply(502);
  }
}
