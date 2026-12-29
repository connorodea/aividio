// Webhook relay for Video Studio on Telnyx Edge Compute.
//
// It gives third-party webhooks (voice agent, telephony) one fixed public URL and
// forwards an allow-listed set of POST paths to the Video Studio API. The body is
// forwarded byte for byte: the API verifies an HMAC signature over the raw body.

export interface RelayEnv {
  /** Base URL of the Video Studio API, for example https://api.example.com. Config only, never from the request. */
  UPSTREAM_URL?: string;
  /** Comma-separated exact paths that may be relayed. Defaults to DEFAULT_ALLOWED_PATHS. */
  ALLOWED_PATHS?: string;
  /** Upstream timeout in milliseconds. Defaults to DEFAULT_TIMEOUT_MS. */
  UPSTREAM_TIMEOUT_MS?: string;
}

export type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

export const DEFAULT_ALLOWED_PATHS = [
  "/v1/fish-agent/webhooks/inbound",
  "/v1/fish-agent/webhooks/events",
  "/v1/fish-agent/action",
];
export const MAX_BODY_BYTES = 1_048_576;
export const DEFAULT_TIMEOUT_MS = 25_000;

// Request headers that carry the webhook's meaning. Everything else is dropped,
// so a caller cannot smuggle cookies, a Host override, or its own x-forwarded-* values.
const FORWARDED_REQUEST_HEADERS = ["content-type", "authorization", "user-agent", "idempotency-key"];
const FORWARDED_REQUEST_PREFIXES = ["x-fish-", "telnyx-", "x-vs-"];

function json(status: number, error: string): Response {
  return new Response(JSON.stringify({ error }), {
    status,
    headers: { "content-type": "application/json" },
  });
}

export function allowedPaths(env: RelayEnv): string[] {
  const raw = (env.ALLOWED_PATHS ?? "").trim();
  if (!raw) return DEFAULT_ALLOWED_PATHS;
  return raw
    .split(",")
    .map((p) => p.trim())
    .filter((p) => p.startsWith("/"));
}

/** Returns the validated upstream origin, or null when the configuration is not safe to use. */
export function upstreamOrigin(env: RelayEnv): string | null {
  const raw = (env.UPSTREAM_URL ?? "").trim();
  if (!raw) return null;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  // https only: the relay must not downgrade a signed webhook to plain text.
  if (url.protocol !== "https:" || url.username || url.password) return null;
  return url.origin + url.pathname.replace(/\/+$/, "");
}

function timeoutMs(env: RelayEnv): number {
  const n = Number(env.UPSTREAM_TIMEOUT_MS);
  return Number.isFinite(n) && n >= 1 ? n : DEFAULT_TIMEOUT_MS;
}

function requestHeaders(req: Request, publicHost: string): Headers {
  const out = new Headers();
  req.headers.forEach((value, key) => {
    const k = key.toLowerCase();
    if (k.startsWith("x-forwarded-")) return;
    if (FORWARDED_REQUEST_HEADERS.includes(k) || FORWARDED_REQUEST_PREFIXES.some((p) => k.startsWith(p))) {
      out.set(k, value);
    }
  });
  // Always mark the call as proxied. The API treats a loopback call with no proxy
  // headers as local and trusted; a relayed call must never look like that.
  out.set("x-forwarded-for", req.headers.get("x-real-ip") ?? "telnyx-edge");
  out.set("x-forwarded-proto", "https");
  out.set("x-forwarded-host", publicHost);
  out.set("x-vs-relay", "telnyx-edge");
  return out;
}

export async function handle(req: Request, env: RelayEnv, fetchImpl: FetchLike): Promise<Response> {
  const url = new URL(req.url);

  if (url.pathname === "/health" || url.pathname.startsWith("/health/")) {
    return new Response("ok");
  }
  if (!allowedPaths(env).includes(url.pathname)) return json(404, "not found");
  if (req.method !== "POST") return json(405, "method not allowed");

  const origin = upstreamOrigin(env);
  if (!origin) return json(503, "relay is not configured");

  const declared = Number(req.headers.get("content-length") ?? "0");
  if (declared > MAX_BODY_BYTES) return json(413, "body too large");
  const body = await req.arrayBuffer();
  if (body.byteLength > MAX_BODY_BYTES) return json(413, "body too large");

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs(env));
  let upstream: Response;
  try {
    upstream = await fetchImpl(origin + url.pathname + url.search, {
      method: "POST",
      headers: requestHeaders(req, url.host),
      body,
      redirect: "manual",
      signal: controller.signal,
    });
  } catch (err) {
    const aborted = err instanceof Error && err.name === "AbortError";
    return aborted ? json(504, "upstream timed out") : json(502, "upstream is not reachable");
  } finally {
    clearTimeout(timer);
  }

  // A redirect would send the signed body to a place the configuration did not name.
  if (upstream.status >= 300 && upstream.status < 400) return json(502, "upstream redirected");

  const headers = new Headers();
  const contentType = upstream.headers.get("content-type");
  if (contentType) headers.set("content-type", contentType);
  return new Response(await upstream.arrayBuffer(), { status: upstream.status, headers });
}
