import { cookies } from "next/headers";

const API_URL = process.env.VS_API_URL ?? "http://localhost:8080";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Job ids are interpolated into API paths, so only canonical UUIDs are accepted. */
export function isJobId(id: string): boolean {
  return UUID.test(id);
}

/** Forward a request to the Python API with the bearer key from the cookie. */
export async function api(path: string, init?: RequestInit): Promise<Response> {
  const jar = await cookies();
  const key = jar.get("vs_key")?.value;
  const headers = new Headers(init?.headers);
  if (key) headers.set("Authorization", `Bearer ${key}`);
  return fetch(`${API_URL}${path}`, { ...init, headers, cache: "no-store" });
}

export function apiUrl(path: string): string {
  return `${API_URL}${path}`;
}
