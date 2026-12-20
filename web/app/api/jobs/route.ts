import { NextRequest, NextResponse } from "next/server";
import { api } from "@/lib/api";
import { FONT_ID, STYLE_ID } from "@/lib/captionFonts";
import { isVisualsId } from "@/lib/visuals";
import { VOICE_ID, validSpeed } from "@/lib/voices";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const res = await api("/v1/jobs?limit=50");
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Caption options are forwarded field by field so nothing unexpected reaches the API. */
function captionOptions(raw: unknown): Record<string, unknown> | null {
  if (typeof raw !== "object" || raw === null) return null;
  const r = raw as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  if (typeof r.style === "string" && /^[a-z0-9-]{1,32}$/.test(r.style)) out.style = r.style;
  for (const key of ["remove_silences", "remove_fillers", "zoom", "hook_title"]) {
    if (typeof r[key] === "boolean") out[key] = r[key];
  }
  if (typeof r.silence_threshold_ms === "number" && Number.isInteger(r.silence_threshold_ms)) {
    out.silence_threshold_ms = r.silence_threshold_ms;
  }
  if (typeof r.hook_text === "string" && r.hook_text.trim()) out.hook_text = r.hook_text.trim().slice(0, 80);
  return out;
}

export async function POST(req: NextRequest): Promise<NextResponse> {
  const input = await req.json().catch(() => null);
  if (typeof input?.source_upload_id === "string") {
    if (!UUID.test(input.source_upload_id)) return NextResponse.json({ error: "invalid upload id" }, { status: 400 });
    const res = await api("/v1/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_upload_id: input.source_upload_id, captions: captionOptions(input.captions) }),
    });
    return new NextResponse(await res.text(), { status: res.status, headers: { "Content-Type": "application/json" } });
  }
  const topic = input?.topic;
  const template = typeof input?.template === "string" ? input.template : "bold";
  if (typeof topic !== "string" || topic.trim().length < 3 || topic.length > 500) {
    return NextResponse.json({ error: "topic must be 3-500 characters" }, { status: 400 });
  }
  if (!/^[a-z0-9-]{1,32}$/.test(template)) {
    return NextResponse.json({ error: "invalid template" }, { status: 400 });
  }
  const narration: Record<string, unknown> = {};
  if (input?.voiceover_upload_id != null) {
    // Narrated by an uploaded recording (VS-11-004/006): the API refuses voice, speed and script alongside it.
    if (typeof input.voiceover_upload_id !== "string" || !UUID.test(input.voiceover_upload_id)) {
      return NextResponse.json({ error: "invalid voiceover upload id" }, { status: 400 });
    }
    narration.voiceover_upload_id = input.voiceover_upload_id;
  }
  if (input?.voice != null) {
    if (typeof input.voice !== "string" || !VOICE_ID.test(input.voice)) {
      return NextResponse.json({ error: "invalid voice" }, { status: 400 });
    }
    narration.voice = input.voice;
  }
  if (input?.speed != null) {
    const speed = validSpeed(input.speed);
    if (speed === null) return NextResponse.json({ error: "speed must be 0.7-1.3" }, { status: 400 });
    narration.speed = speed;
  }
  if (input?.caption_style != null) {
    if (typeof input.caption_style !== "string" || !STYLE_ID.test(input.caption_style)) {
      return NextResponse.json({ error: "invalid caption style" }, { status: 400 });
    }
    narration.caption_style = input.caption_style;
  }
  if (input?.caption_font != null) {
    if (typeof input.caption_font !== "string" || !FONT_ID.test(input.caption_font)) {
      return NextResponse.json({ error: "invalid caption font" }, { status: 400 });
    }
    narration.caption_font = input.caption_font;
  }
  if (typeof input?.caption_emoji === "boolean") narration.caption_emoji = input.caption_emoji;
  if (input?.visuals != null) {
    if (!isVisualsId(input.visuals)) return NextResponse.json({ error: "visuals must be ai or stock" }, { status: 400 });
    narration.visuals = input.visuals;
  }
  if (input?.script != null) {
    if (typeof input.script !== "string" || input.script.trim().length < 20 || input.script.length > 5000) {
      return NextResponse.json({ error: "script must be 20-5000 characters" }, { status: 400 });
    }
    narration.script = input.script.trim();
  }
  // Transition names are checked by the API (422 on an unknown name); only the shape is checked here.
  const look: Record<string, unknown> = {};
  if (input?.transition !== undefined) {
    if (typeof input.transition !== "string" || !/^[a-z0-9-]{1,32}$/.test(input.transition)) {
      return NextResponse.json({ error: "invalid transition" }, { status: 400 });
    }
    look.transition = input.transition;
  }
  if (input?.effects !== undefined) {
    if (typeof input.effects !== "boolean") return NextResponse.json({ error: "invalid effects" }, { status: 400 });
    look.effects = input.effects;
  }
  const res = await api("/v1/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ topic: topic.trim(), template, ...narration, ...look }),
  });
  const body = await res.text();
  return new NextResponse(body, { status: res.status, headers: { "Content-Type": "application/json" } });
}
