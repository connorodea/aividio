import { NextRequest } from "next/server";
import { api, isJobId } from "@/lib/api";

const privateHeaders = { "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer" };

export async function GET(req: NextRequest, { params }: { params: Promise<{ assetId: string }> }) {
  const { assetId } = await params;
  if (!isJobId(assetId)) return new Response(null, { status: 404, headers: privateHeaders });

  const headers = new Headers();
  for (const key of ["range", "if-range"]) {
    const value = req.headers.get(key);
    if (value) headers.set(key, value);
  }
  const media = await api(`/v1/studio/drive-media/assets/${assetId}/content`, { headers, signal: req.signal });
  const out = new Headers(privateHeaders);
  for (const key of ["accept-ranges", "content-range", "content-length", "content-type", "etag", "last-modified"]) {
    const value = media.headers.get(key);
    if (value) out.set(key, value);
  }
  if (media.ok) {
    const type = (media.headers.get("content-type") ?? "").split(";")[0].toLowerCase();
    const preview = /^(image\/(png|jpeg|webp)|video\/(mp4|webm|quicktime)|audio\/(mpeg|mp4|wav|x-wav))$/.test(type);
    out.set("Content-Disposition", preview ? "inline" : "attachment");
  }
  return new Response(media.body, { status: media.status, headers: out });
}
