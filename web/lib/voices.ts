/** A narration voice from GET /v1/voices. */
export type Voice = {
  id: string;
  name: string;
  language: string;
  language_name: string;
  gender: string;
};

export const VOICE_ID = /^[a-z][fm]_[a-z0-9]{1,40}$/;
export const MIN_SPEED = 0.7;
export const MAX_SPEED = 1.3;

/** Keep only well-formed voices; anything else from the API is dropped. */
export function parseVoices(raw: unknown): Voice[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((v) => {
    if (typeof v !== "object" || v === null) return [];
    const r = v as Record<string, unknown>;
    if (typeof r.id !== "string" || !VOICE_ID.test(r.id)) return [];
    const str = (k: string) => (typeof r[k] === "string" ? (r[k] as string) : "");
    return [{ id: r.id, name: str("name") || r.id, language: str("language"), language_name: str("language_name"), gender: str("gender") }];
  });
}

/** A speed the API accepts (0.7-1.3), or null. */
export function validSpeed(raw: unknown): number | null {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= MIN_SPEED && raw <= MAX_SPEED ? raw : null;
}
