import { api } from "./api";
import { parseCaptionStyles, type CaptionStyleOption } from "./captionStyles";
import { parseTemplates, type Template } from "./templates";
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

/** Installed narration voices; empty when the server narrates with espeak or the API is down. */
export async function getVoices(): Promise<Voice[]> {
  try {
    const res = await api("/v1/voices");
    if (!res.ok) return [];
    return parseVoices(await res.json());
  } catch {
    return [];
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
