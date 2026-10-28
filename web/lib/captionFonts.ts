/** A tenant caption font from GET /v1/caption-fonts. */
export type CaptionFont = { id: string; name: string; format: string };

export const FONT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const STYLE_ID = /^[a-z0-9-]{1,32}$/;

/** Keep only well-formed fonts; anything else from the API is dropped. */
export function parseCaptionFonts(raw: unknown): CaptionFont[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((f) => {
    if (typeof f !== "object" || f === null) return [];
    const r = f as Record<string, unknown>;
    if (typeof r.id !== "string" || !FONT_ID.test(r.id)) return [];
    const name = typeof r.name === "string" && r.name ? r.name : r.id;
    return [{ id: r.id, name, format: typeof r.format === "string" ? r.format : "" }];
  });
}
