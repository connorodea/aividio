export interface CaptionStyle {
  font_size: number;
  text_color: string;
  stroke_color: string | null;
  stroke_width: number;
  box_color: string | null;
  max_width_ratio: number;
  y_ratio: number;
}

export interface Template {
  id: string;
  name: string;
  description: string;
  caption_style: CaptionStyle | null;
}

export type Confidence = "none" | "low" | "medium" | "high";

export interface Recommendation {
  template: string;
  confidence: Confidence;
  reason: string | null;
}

const HEX = /^#[0-9a-f]{3,8}$/i;

function num(v: unknown, fallback: number): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback;
}

function color(v: unknown): string | null {
  return typeof v === "string" && HEX.test(v) ? v : null;
}

function parseStyle(raw: unknown): CaptionStyle | null {
  if (typeof raw !== "object" || raw === null) return null;
  const s = raw as Record<string, unknown>;
  return {
    font_size: num(s.font_size, 64),
    text_color: color(s.text_color) ?? "#FFFFFF",
    stroke_color: color(s.stroke_color),
    stroke_width: num(s.stroke_width, 0),
    box_color: color(s.box_color),
    max_width_ratio: Math.min(1, Math.max(0.2, num(s.max_width_ratio, 0.86))),
    y_ratio: Math.min(0.95, Math.max(0.05, num(s.y_ratio, 0.7))),
  };
}

/** Validates the /api/templates payload; malformed rows are dropped rather than trusted. */
export function parseTemplates(data: unknown): Template[] {
  if (!Array.isArray(data)) return [];
  const list: Template[] = [];
  for (const row of data) {
    if (typeof row !== "object" || row === null) continue;
    const { id, name, description, caption_style } = row as Record<string, unknown>;
    if (typeof id !== "string" || !id || typeof name !== "string" || !name) continue;
    list.push({
      id,
      name,
      description: typeof description === "string" ? description : "",
      caption_style: parseStyle(caption_style),
    });
  }
  return list;
}

export function parseRecommendation(data: unknown): Recommendation | null {
  if (typeof data !== "object" || data === null) return null;
  const { template, confidence, reason } = data as Record<string, unknown>;
  if (typeof template !== "string") return null;
  if (confidence !== "none" && confidence !== "low" && confidence !== "medium" && confidence !== "high") return null;
  return { template, confidence, reason: typeof reason === "string" ? reason : null };
}

/** CSS hex with alpha (#RRGGBBAA) is valid in browsers, so API colours are used as-is. */
export function scene(id: string): string {
  // A stand-in backdrop for previews; picked from the id so each template keeps the same look.
  const scenes = [
    "radial-gradient(120% 80% at 30% 20%, #3b4a6b 0%, #161b2b 55%, #07090f 100%)",
    "radial-gradient(120% 90% at 70% 15%, #b9c6cf 0%, #6d7f8c 45%, #26313a 100%)",
    "radial-gradient(110% 80% at 50% 0%, #6a3fa0 0%, #2a1748 55%, #0d0717 100%)",
    "radial-gradient(120% 90% at 20% 10%, #5d8f8a 0%, #2b4a52 50%, #0f1d22 100%)",
    "radial-gradient(120% 80% at 80% 20%, #a0573a 0%, #4a2618 55%, #140a06 100%)",
    "radial-gradient(120% 80% at 40% 10%, #3f7a4f 0%, #1c3a26 55%, #08130c 100%)",
  ];
  const known: Record<string, number> = { bold: 0, minimal: 1, karaoke: 2, calm: 3 };
  if (id in known) return scenes[known[id]];
  let h = 0;
  for (const c of id) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return scenes[h % scenes.length];
}
