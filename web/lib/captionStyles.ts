export interface CaptionStyleOption {
  id: string;
  name: string;
  description: string;
  animation: string;
  accent_color: string;
}

const HEX = /^#[0-9a-f]{6}$/i;

/** Validates GET /v1/caption-styles; malformed rows are dropped. */
export function parseCaptionStyles(data: unknown): CaptionStyleOption[] {
  if (!Array.isArray(data)) return [];
  const out: CaptionStyleOption[] = [];
  for (const row of data) {
    if (typeof row !== "object" || row === null) continue;
    const r = row as Record<string, unknown>;
    if (typeof r.id !== "string" || !/^[a-z0-9-]{1,32}$/.test(r.id) || typeof r.name !== "string") continue;
    out.push({
      id: r.id,
      name: r.name,
      description: typeof r.description === "string" ? r.description : "",
      animation: typeof r.animation === "string" ? r.animation : "",
      accent_color: typeof r.accent_color === "string" && HEX.test(r.accent_color) ? r.accent_color : "#FFE14D",
    });
  }
  return out;
}

/** Still preview drawn by the real caption renderer (scripts/caption_style_previews.py). */
export function previewUrl(id: string): string {
  return `/caption-styles/${id}.png`;
}
