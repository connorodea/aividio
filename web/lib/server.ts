import { api } from "./api";
import { parseTemplates, type Template } from "./templates";
import type { Job } from "./types";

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

export async function getTemplates(): Promise<Template[]> {
  try {
    const res = await api("/v1/templates");
    if (!res.ok) return [];
    return parseTemplates(await res.json());
  } catch {
    return [];
  }
}
