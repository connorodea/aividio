/** A narration voice from GET /v1/voices. */
export type Voice = {
  id: string;
  name: string;
  language: string;
  language_name: string;
  gender: string;
  provider: "kokoro" | "voicebox" | "fish_audio";
};

/** Voice references accepted by the dashboard job form. */
export const VOICE_ID = /^(?:[a-z][fm]_[a-z0-9]{1,40}|(?:voicebox|fish):[A-Za-z0-9][A-Za-z0-9_-]{0,63})$/;

export function isVoiceboxVoice(id: string): boolean {
  return id.startsWith("voicebox:");
}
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
    const provider = r.id.startsWith("fish:") ? "fish_audio" : r.provider === "voicebox" || isVoiceboxVoice(r.id) ? "voicebox" : "kokoro";
    return [
      { id: r.id, name: str("name") || r.id, language: str("language"), language_name: str("language_name"), gender: str("gender"), provider },
    ];
  });
}

/** A speed the API accepts (0.7-1.3), or null. */
export function validSpeed(raw: unknown): number | null {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= MIN_SPEED && raw <= MAX_SPEED ? raw : null;
}
