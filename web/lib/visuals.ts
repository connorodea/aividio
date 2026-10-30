/** Per-job visuals from GET /v1/visuals: paid AI images/clips or free stock footage. */
export type VisualsId = "ai" | "stock";

export type VisualsOption = { id: VisualsId; name: string; available: boolean; cost_note: string };

export type VisualsCatalog = { default: VisualsId | null; options: VisualsOption[] };

export function isVisualsId(v: unknown): v is VisualsId {
  return v === "ai" || v === "stock";
}

/** Keep only well-formed options; an unreadable answer leaves the choice to the server. */
export function parseVisuals(raw: unknown): VisualsCatalog {
  if (typeof raw !== "object" || raw === null) return { default: null, options: [] };
  const r = raw as Record<string, unknown>;
  const options = (Array.isArray(r.options) ? r.options : []).flatMap((o) => {
    if (typeof o !== "object" || o === null) return [];
    const x = o as Record<string, unknown>;
    if (!isVisualsId(x.id)) return [];
    return [
      {
        id: x.id,
        name: typeof x.name === "string" ? x.name : x.id,
        available: x.available === true,
        cost_note: typeof x.cost_note === "string" ? x.cost_note : "",
      },
    ];
  });
  return { default: isVisualsId(r.default) ? r.default : null, options };
}
