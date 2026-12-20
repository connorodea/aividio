import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";

export const dynamic = "force-dynamic";

const PATH = "/v1/integrations/voicebox";

async function relay(res: Response): Promise<NextResponse> {
  if (res.status === 204) return new NextResponse(null, { status: 204 });
  return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
}

export async function GET(): Promise<NextResponse> {
  return relay(await api(PATH));
}

/** Only `base_url` and `token` reach the API; the token is forwarded only when the user typed one. */
export async function PUT(req: NextRequest): Promise<NextResponse> {
  const input = await req.json().catch(() => null);
  const baseUrl = input?.base_url;
  if (typeof baseUrl !== "string" || baseUrl.trim().length < 8 || baseUrl.length > 2048) {
    return NextResponse.json({ error: "Enter the https URL of your Voicebox server." }, { status: 400 });
  }
  const body: Record<string, unknown> = { base_url: baseUrl.trim() };
  if (input?.token === null) body.token = null;
  else if (typeof input?.token === "string" && input.token.length <= 4096) body.token = input.token;
  return relay(
    await api(PATH, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  );
}

export async function DELETE(): Promise<NextResponse> {
  return relay(await api(PATH, { method: "DELETE" }));
}
