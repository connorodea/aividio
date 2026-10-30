import { api } from "./api";
import { parseCaptionFonts, type CaptionFont } from "./captionFonts";
import { parseCaptionStyles, type CaptionStyleOption } from "./captionStyles";
import { parseTemplates, type Template } from "./templates";
import { parseVisuals, type VisualsCatalog } from "./visuals";
import { parseVoices, type Voice } from "./voices";
import type { Account, Job } from "./types";

/** Server-side reads that degrade to null instead of crashing the page when the API is down. */
export async function getJobs(limit: number): Promise<Job[] | null> {
  try {
    const res = await api(`/v1/jobs?limit=${limit}`);
    if (!res.ok) return null;
    const data = await res.json();
    return Array.isArray(data) ? (data as Job[]) : null;
  } catch {
    return null;
  }
}

export async function getCaptionStyles(): Promise<CaptionStyleOption[]> {
  try {
    const res = await api("/v1/caption-styles");
    if (!res.ok) return [];
    return parseCaptionStyles(await res.json());
  } catch {
    return [];
  }
}

/** Plan name and limits; null when the API is unreachable (the upload form then hides the caps). */
export async function getAccount(): Promise<Account | null> {
  try {
    const res = await api("/v1/account");
    if (!res.ok) return null;
    const data = await res.json();
    if (typeof data?.plan !== "string" || typeof data?.limits !== "object" || data.limits === null) return null;
    return { plan: data.plan, limits: data.limits };
  } catch {
    return null;
  }
}

/** This tenant's uploaded caption fonts; empty when there are none or the API is down. */
export async function getCaptionFonts(): Promise<CaptionFont[]> {
  try {
    const res = await api("/v1/caption-fonts");
    if (!res.ok) return [];
    return parseCaptionFonts(await res.json());
  } catch {
    return [];
  }
}

/** Narration voices (Kokoro on this server, then the user's Voicebox profiles); empty when the API is down.
 *  `voiceboxError` is set when a Voicebox is connected but could not be listed. */
export async function getVoices(): Promise<{ voices: Voice[]; voiceboxError: string | null }> {
  try {
    const res = await api("/v1/voices");
    if (!res.ok) return { voices: [], voiceboxError: null };
    return { voices: parseVoices(await res.json()), voiceboxError: res.headers.get("x-voicebox-error") };
  } catch {
    return { voices: [], voiceboxError: null };
  }
}

export type VoiceboxConnection = { base_url: string; has_token: boolean; updated_at: string };

/** The user's saved Voicebox connection; null when there is none or the API is down. */
export async function getVoiceboxConnection(): Promise<VoiceboxConnection | null> {
  try {
    const res = await api("/v1/integrations/voicebox");
    if (!res.ok) return null;
    const d = await res.json();
    if (typeof d?.base_url !== "string") return null;
    return { base_url: d.base_url, has_token: d.has_token === true, updated_at: String(d.updated_at ?? "") };
  } catch {
    return null;
  }
}

/** The per-job visuals choices and their cost notes; no options when the API is down (the server default applies). */
export async function getVisuals(): Promise<VisualsCatalog> {
  try {
    const res = await api("/v1/visuals");
    if (!res.ok) return { default: null, options: [] };
    return parseVisuals(await res.json());
  } catch {
    return { default: null, options: [] };
  }
}

export async function getTemplates(): Promise<Template[]> {
  try {
    const res = await api("/v1/templates");
    if (!res.ok) return [];
    return parseTemplates(await res.json());
  } catch {
    return [];
  }
}
