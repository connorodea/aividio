/**
 * Dependency-free transport for the future native client.
 *
 * The host app supplies a tenant API key from secure storage. This module does
 * not persist keys, render media, perform automatic retries, or use provider
 * credentials. Contract: docs/API.md.
 */

export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface Job {
  id: string;
  topic: string;
  template: string;
  status: JobStatus;
  stage: string | null;
  progress: number;
  created_at: string;
}

export interface TopicJobRequest {
  topic: string;
  template?: string;
  visuals?: "stock" | "ai";
}

export interface DownloadLinks {
  expires_in: number;
  files: Record<string, string>;
}

export type ApiErrorKind = "auth" | "rate_limit" | "quota" | "conflict" | "validation" |
  "not_found" | "server" | "http" | "network" | "cancelled" | "protocol";

export class StudioApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number | null;
  readonly retryAfterSeconds: number | null;

  constructor(kind: ApiErrorKind, status: number | null = null, retryAfterSeconds: number | null = null) {
    super("Video Studio API: " + kind);
    this.name = "StudioApiError";
    this.kind = kind;
    this.status = status;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export interface StudioApiOptions {
  baseUrl: string;
  getApiKey: () => string | null | Promise<string | null>;
  fetchImpl?: typeof fetch;
  allowInsecureLoopback?: boolean;
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const STATUSES = new Set<string>(["queued", "running", "succeeded", "failed", "cancelled"]);
const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

function originOf(raw: string, allowInsecureLoopback: boolean): string {
  const url = new URL(raw);
  const local = allowInsecureLoopback && url.protocol === "http:" && LOOPBACK.has(url.hostname);
  if ((url.protocol !== "https:" && !local) || url.username || url.password ||
      url.pathname !== "/" || url.search || url.hash) {
    throw new Error("Use an HTTPS server origin (HTTP loopback is development-only)");
  }
  return url.origin;
}

function jobPath(id: string): string {
  if (!UUID.test(id)) throw new Error("Invalid job identifier");
  return "/v1/jobs/" + id;
}

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new StudioApiError("protocol");
  }
  return value as Record<string, unknown>;
}

function parseJob(raw: unknown): Job {
  const v = object(raw);
  if (typeof v.id !== "string" || !UUID.test(v.id) ||
      typeof v.topic !== "string" || typeof v.template !== "string" ||
      typeof v.status !== "string" || !STATUSES.has(v.status) ||
      (v.stage !== null && typeof v.stage !== "string") ||
      typeof v.progress !== "number" || !Number.isFinite(v.progress) ||
      typeof v.created_at !== "string" || !Number.isFinite(Date.parse(v.created_at))) {
    throw new StudioApiError("protocol");
  }
  return {
    id: v.id, topic: v.topic, template: v.template, status: v.status as JobStatus,
    stage: v.stage, progress: v.progress, created_at: v.created_at,
  };
}

function retryAfter(response: Response): number | null {
  const header = response.headers.get("Retry-After");
  if (!header || !/^\d+$/.test(header)) return null;
  const n = Number(header);
  return Number.isSafeInteger(n) ? n : null;
}

async function responseError(response: Response): Promise<StudioApiError> {
  const s = response.status;
  let kind: ApiErrorKind = s === 401 || s === 403 ? "auth" :
    s === 404 ? "not_found" : s === 409 ? "conflict" : s === 422 ? "validation" :
    s === 429 ? "rate_limit" : s >= 500 ? "server" : "http";
  if (s === 429) {
    try {
      const raw: unknown = await response.json();
      const detail = object(raw).detail;
      if (typeof detail === "string" && /monthly render quota|monthly budget/i.test(detail)) kind = "quota";
    } catch {
      // Keep the status-derived error; never include server bodies in error messages.
    }
  }
  return new StudioApiError(kind, s, retryAfter(response));
}

export class StudioApi {
  readonly origin: string;
  private readonly getApiKey: StudioApiOptions["getApiKey"];
  private readonly fetchImpl: typeof fetch;

  constructor(options: StudioApiOptions) {
    this.origin = originOf(options.baseUrl, options.allowInsecureLoopback === true);
    this.getApiKey = options.getApiKey;
    this.fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  }

  private async request(path: string, init: RequestInit = {}): Promise<unknown> {
    let key: string | null;
    try {
      key = await this.getApiKey();
    } catch {
      throw new StudioApiError("auth");
    }
    if (!key || /[^\x21-\x7e]/.test(key)) throw new StudioApiError("auth");
    if (init.signal?.aborted) throw new StudioApiError("cancelled");
    const headers = new Headers(init.headers);
    headers.set("Authorization", "Bearer " + key);
    headers.set("Accept", "application/json");
    let response: Response;
    try {
      response = await this.fetchImpl(this.origin + path, { ...init, headers, redirect: "error" });
    } catch {
      throw new StudioApiError(init.signal?.aborted ? "cancelled" : "network");
    }
    // Native runtime support for redirect:error must be verified before shipping.
    if (response.redirected || (response.url && new URL(response.url).origin !== this.origin)) {
      throw new StudioApiError("protocol");
    }
    if (!response.ok) throw await responseError(response);
    try {
      return await response.json();
    } catch {
      throw new StudioApiError(init.signal?.aborted ? "cancelled" : "protocol");
    }
  }

  async createTopicJob(input: TopicJobRequest, idempotencyKey: string, signal?: AbortSignal): Promise<Job> {
    const topic = input.topic.trim();
    if (topic.length < 3 || topic.length > 500) throw new Error("Topic must be 3–500 characters");
    if (!/^[\x21-\x7e]{1,128}$/.test(idempotencyKey)) throw new Error("Invalid idempotency key");
    const body = { topic, ...(input.template !== undefined ? { template: input.template } : {}),
      visuals: input.visuals ?? "stock" };
    return parseJob(await this.request("/v1/jobs", {
      method: "POST", signal, headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
      body: JSON.stringify(body),
    }));
  }

  async getJob(id: string, signal?: AbortSignal): Promise<Job> {
    return parseJob(await this.request(jobPath(id), { signal }));
  }

  async listJobs(options: { limit?: number; before?: string; signal?: AbortSignal } = {}): Promise<Job[]> {
    const params = new URLSearchParams();
    if (options.limit !== undefined) {
      if (!Number.isInteger(options.limit) || options.limit < 1 || options.limit > 100) {
        throw new Error("Limit must be an integer between 1 and 100");
      }
      params.set("limit", String(options.limit));
    }
    if (options.before !== undefined) {
      if (!Number.isFinite(Date.parse(options.before))) throw new Error("Invalid pagination timestamp");
      params.set("before", options.before);
    }
    const query = params.toString();
    const raw = await this.request("/v1/jobs" + (query ? "?" + query : ""), { signal: options.signal });
    if (!Array.isArray(raw)) throw new StudioApiError("protocol");
    return raw.map(parseJob);
  }

  async cancelJob(id: string, signal?: AbortSignal): Promise<Job> {
    return parseJob(await this.request(jobPath(id) + "/cancel", { method: "POST", signal }));
  }

  async getJobFiles(id: string, signal?: AbortSignal): Promise<DownloadLinks> {
    const raw = object(await this.request(jobPath(id) + "/files", { signal }));
    if (typeof raw.expires_in !== "number" || !Number.isSafeInteger(raw.expires_in) || raw.expires_in <= 0) {
      throw new StudioApiError("protocol");
    }
    const files: Record<string, string> = Object.create(null);
    for (const [name, value] of Object.entries(object(raw.files))) {
      if (typeof value !== "string" || !name || name.includes("/") || name.includes("\\")) {
        throw new StudioApiError("protocol");
      }
      let url: URL;
      try {
        url = new URL(value, this.origin);
      } catch {
        throw new StudioApiError("protocol");
      }
      if (url.origin !== this.origin || url.username || url.password || url.hash ||
          !/^\/v1\/media\/[^/]+$/.test(url.pathname)) {
        throw new StudioApiError("protocol");
      }
      // Signed URLs are credentials themselves: callers must not attach the API key.
      files[name] = url.href;
    }
    return { expires_in: raw.expires_in, files };
  }
}

export function isTerminal(status: JobStatus): boolean {
  return status === "succeeded" || status === "failed" || status === "cancelled";
}
