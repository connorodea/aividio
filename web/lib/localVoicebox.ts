/**
 * "Voicebox on this computer" (VS-11-006, docs/VOICEBOX.md): the BROWSER calls a Voicebox running on the user's own
 * computer. Our server never sees this URL: it is kept in localStorage and every request below is a browser fetch.
 * The speech is then uploaded as a voiceover (lib/upload.ts) and the job narrates with it.
 *
 * Voicebox REST contract (jamiepine/voicebox 8af7efe, the same one src/video_studio/providers/voicebox.py uses):
 * GET /health, GET /profiles, POST /generate -> {id}, GET /history/{id} -> {status}, GET /audio/{id} -> audio bytes.
 */

export const LOCAL_VOICEBOX_DEFAULT = "http://127.0.0.1:17493";
export const LOCAL_VOICE_PREFIX = "local:";
const STORAGE_KEY = "vs.voicebox.local";

/** Voicebox profile ids, as the server-side client accepts them. */
const PROFILE_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
/** Languages POST /generate accepts (voicebox backend/models.py GenerationRequest.language). */
const LANGUAGES = new Set("zh en ja ko de fr ru pt es it he ar da el fi hi ms nl no pl sv sw tr".split(" "));
const MAX_PROFILES = 500;
/** The API's voiceover upload limit (ingest.MAX_AUDIO_BYTES). */
export const MAX_AUDIO_BYTES = 150 * 1024 * 1024;
const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

export type LocalVoiceboxErrorKind =
  | "invalid_url"
  | "unreachable"
  | "cors"
  | "bad_response"
  | "timeout"
  | "http"
  | "generation_failed"
  | "cancelled";

export class LocalVoiceboxError extends Error {
  constructor(
    readonly kind: LocalVoiceboxErrorKind,
    message: string,
    readonly status?: number,
  ) {
    super(message);
    this.name = "LocalVoiceboxError";
  }
}

export interface LocalProfile {
  id: string;
  name: string;
  language: string;
}

export interface LocalHealth {
  status: string;
  modelLoaded: boolean;
}

export interface LocalSpeech {
  generationId: string;
  audio: Blob;
  /** A file name the voiceover upload accepts (.wav, .mp3 or .m4a), from the audio's type. */
  filename: string;
}

export interface ClientDeps {
  fetch?: typeof fetch;
  sleep?: (ms: number) => Promise<void>;
  now?: () => number;
  /** The dashboard's origin, named in the CORS help. Defaults to window.location.origin. */
  origin?: string;
  /** Per-request timeout. Generation itself is waited for by polling, so this stays short. */
  timeoutMs?: number;
  pollMs?: number;
}

/** The canonical form of a local Voicebox URL, or LocalVoiceboxError("invalid_url") saying what is wrong. */
export function normalizeLocalUrl(raw: string): string {
  const text = (raw ?? "").trim();
  if (/^[\w.-]+:\d+(\/|$)/.test(text) || /^(localhost|\d+\.\d+\.\d+\.\d+)(\/|$)/.test(text)) {
    throw new LocalVoiceboxError("invalid_url", `Start the address with http://, for example http://${text}.`);
  }
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    throw new LocalVoiceboxError("invalid_url", "Enter a full address, for example http://127.0.0.1:17493.");
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new LocalVoiceboxError("invalid_url", "The address must start with http:// or https://.");
  }
  if (url.username || url.password) throw new LocalVoiceboxError("invalid_url", "Remove the user name and password from the address.");
  if (url.search || url.hash) throw new LocalVoiceboxError("invalid_url", "Remove the ? or # part from the address.");
  // Only this computer: the dashboard's CSP (next.config.ts connect-src) allows loopback only, and an https page may
  // call plain http only on loopback (anything else is mixed content).
  if (!LOOPBACK.has(url.hostname)) {
    throw new LocalVoiceboxError(
      "invalid_url",
      "Use 127.0.0.1 or localhost: this mode is for a Voicebox on this computer. For another machine, use \"On a server (https)\".",
    );
  }
  return `${url.protocol}//${url.host}${url.pathname.replace(/\/+$/, "")}`;
}

/** The saved local Voicebox URL, or null. Browser only; never sent to our API. */
export function loadLocalVoicebox(): string | null {
  try {
    const v = globalThis.localStorage?.getItem(STORAGE_KEY);
    return v ? normalizeLocalUrl(v) : null;
  } catch {
    return null;
  }
}

const listeners = new Set<() => void>();

export function saveLocalVoicebox(url: string): void {
  globalThis.localStorage?.setItem(STORAGE_KEY, normalizeLocalUrl(url));
  listeners.forEach((listener) => listener());
}

export function clearLocalVoicebox(): void {
  globalThis.localStorage?.removeItem(STORAGE_KEY);
  listeners.forEach((listener) => listener());
}

/** Calls `listener` when the saved address changes: in this tab, or in another one (the `storage` event). */
export function subscribeLocalVoicebox(listener: () => void): () => void {
  listeners.add(listener);
  globalThis.addEventListener?.("storage", listener);
  return () => {
    listeners.delete(listener);
    globalThis.removeEventListener?.("storage", listener);
  };
}

export function isLocalVoice(id: string): boolean {
  return id.startsWith(LOCAL_VOICE_PREFIX);
}

/** Keep only well-formed profiles from GET /profiles. */
export function parseProfiles(raw: unknown): LocalProfile[] {
  if (!Array.isArray(raw)) throw new Error("profiles is not a list");
  return raw.slice(0, MAX_PROFILES).flatMap((p) => {
    if (typeof p !== "object" || p === null) return [];
    const r = p as Record<string, unknown>;
    if (typeof r.id !== "string" || !PROFILE_ID.test(r.id)) return [];
    const name = typeof r.name === "string" && r.name.trim() ? r.name.trim().slice(0, 120) : r.id;
    const language = typeof r.language === "string" && r.language.trim() ? r.language.trim().slice(0, 8) : "en";
    return [{ id: r.id, name, language }];
  });
}

/** A voiceover file name for the audio's type. Voicebox writes WAV; MP3/M4A are accepted too. */
export function audioFilename(type: string): string {
  const t = type.split(";")[0].trim().toLowerCase();
  if (t === "audio/mpeg" || t === "audio/mp3") return "voiceover.mp3";
  if (t === "audio/mp4" || t === "audio/x-m4a" || t === "audio/m4a" || t === "audio/aac") return "voiceover.m4a";
  return "voiceover.wav";
}

function detail(body: unknown): string {
  if (body && typeof body === "object" && typeof (body as { detail?: unknown }).detail === "string") {
    return `: ${((body as { detail: string }).detail).slice(0, 200)}`;
  }
  return "";
}

export class LocalVoiceboxClient {
  readonly baseUrl: string;
  readonly host: string;
  private readonly fetchFn: typeof fetch;
  private readonly sleep: (ms: number) => Promise<void>;
  private readonly now: () => number;
  private readonly origin: string;
  private readonly timeoutMs: number;
  private readonly pollMs: number;

  constructor(baseUrl: string, deps: ClientDeps = {}) {
    this.origin = deps.origin ?? globalThis.location?.origin ?? "";
    this.baseUrl = normalizeLocalUrl(baseUrl);
    this.host = new URL(this.baseUrl).host;
    this.fetchFn = deps.fetch ?? ((...a) => globalThis.fetch(...a));
    this.sleep = deps.sleep ?? ((ms) => new Promise((r) => setTimeout(r, ms)));
    this.now = deps.now ?? (() => Date.now());
    this.timeoutMs = deps.timeoutMs ?? 15_000;
    this.pollMs = deps.pollMs ?? 1000;
  }

  /** One request with a timeout. Network failures are told apart: CORS blocked (the server answers an opaque
   * no-cors probe) vs unreachable (nothing answers, or the browser's local-network permission was refused). */
  private async send(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<Response> {
    const url = this.baseUrl + path;
    const ctl = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      ctl.abort();
    }, this.timeoutMs);
    const onAbort = () => ctl.abort();
    signal?.addEventListener("abort", onAbort, { once: true });
    try {
      return await this.fetchFn(url, { ...init, signal: ctl.signal, credentials: "omit", cache: "no-store" });
    } catch {
      if (signal?.aborted) throw new LocalVoiceboxError("cancelled", "Cancelled.");
      if (timedOut) {
        throw new LocalVoiceboxError(
          "timeout",
          `Voicebox at ${this.host} did not answer within ${Math.round(this.timeoutMs / 1000)} s. Check that it is not busy, then try again.`,
        );
      }
      throw await this.classifyNetworkError(url);
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
    }
  }

  private async classifyNetworkError(url: string): Promise<LocalVoiceboxError> {
    let answered = false;
    try {
      await this.fetchFn(url, { mode: "no-cors", credentials: "omit", cache: "no-store", signal: AbortSignal.timeout(this.timeoutMs) });
      answered = true;
    } catch {
      // nothing listens there, or the browser refused to reach the local network
    }
    if (answered) {
      return new LocalVoiceboxError(
        "cors",
        `Voicebox at ${this.host} answered, but it blocks requests from this site (CORS). Restart Voicebox with ` +
          `VOICEBOX_CORS_ORIGINS=${this.origin || "<this dashboard's address>"}, then test again.`,
      );
    }
    return new LocalVoiceboxError(
      "unreachable",
      `Cannot reach Voicebox at ${this.host}. Check that Voicebox is running on this computer at that address. ` +
        `If your browser asks to allow access to devices on your local network, click Allow.`,
    );
  }

  private async json(path: string, init?: RequestInit, signal?: AbortSignal, notFound?: string): Promise<unknown> {
    const res = await this.send(path, init, signal);
    let body: unknown;
    let parsed = true;
    try {
      body = await res.json();
    } catch {
      parsed = false;
    }
    if (!res.ok) {
      if (res.status === 404 && notFound) throw new LocalVoiceboxError("http", `Voicebox at ${this.host}: ${notFound}`, 404);
      throw new LocalVoiceboxError("http", `Voicebox at ${this.host} returned HTTP ${res.status}${parsed ? detail(body) : ""}.`, res.status);
    }
    if (!parsed) {
      throw new LocalVoiceboxError(
        "bad_response",
        `The server at ${this.host} did not answer like Voicebox (the response to ${path} is not JSON). Check the port.`,
      );
    }
    return body;
  }

  async health(signal?: AbortSignal): Promise<LocalHealth> {
    const data = await this.json("/health", undefined, signal, "there is no /health here. Is this a Voicebox server?");
    if (typeof data !== "object" || data === null || !("status" in data)) {
      throw new LocalVoiceboxError("bad_response", `The server at ${this.host} answered /health, but not like Voicebox.`);
    }
    const d = data as Record<string, unknown>;
    return { status: String(d.status).slice(0, 32), modelLoaded: d.model_loaded === true };
  }

  async profiles(signal?: AbortSignal): Promise<LocalProfile[]> {
    const data = await this.json("/profiles", undefined, signal);
    try {
      return parseProfiles(data);
    } catch {
      throw new LocalVoiceboxError("bad_response", `Voicebox at ${this.host} sent its voices in a format this page does not know.`);
    }
  }

  /** Start one generation and return its id. */
  async generate(profile: LocalProfile, text: string, signal?: AbortSignal): Promise<string> {
    const body: Record<string, unknown> = { profile_id: profile.id, text };
    if (LANGUAGES.has(profile.language)) body.language = profile.language;
    const data = await this.json(
      "/generate",
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
      signal,
      `the voice "${profile.name}" is no longer on this Voicebox. Reload the page to see its voices.`,
    );
    const id = typeof data === "object" && data !== null ? (data as Record<string, unknown>).id : null;
    if (typeof id !== "string" || !PROFILE_ID.test(id)) {
      throw new LocalVoiceboxError("bad_response", `Voicebox at ${this.host} did not return a generation id.`);
    }
    return id;
  }

  /** Poll GET /history/{id} until the generation completes, fails, or `deadlineMs` passes. */
  async wait(id: string, deadlineMs: number, onState?: (state: string) => void, signal?: AbortSignal): Promise<void> {
    const end = this.now() + deadlineMs;
    for (;;) {
      const data = await this.json(`/history/${id}`, undefined, signal, "the generation disappeared.");
      const d = (typeof data === "object" && data !== null ? data : {}) as Record<string, unknown>;
      const state = typeof d.status === "string" ? d.status : "";
      if (state === "completed") return;
      if (state === "failed") {
        const why = typeof d.error === "string" && d.error.trim() ? d.error.trim().slice(0, 200) : "no reason given";
        throw new LocalVoiceboxError("generation_failed", `Voicebox at ${this.host} could not make the speech: ${why}.`);
      }
      onState?.(state || "waiting");
      if (this.now() >= end) {
        throw new LocalVoiceboxError(
          "timeout",
          `Voicebox at ${this.host} did not finish the speech within ${Math.round(deadlineMs / 1000)} s.`,
        );
      }
      if (signal?.aborted) throw new LocalVoiceboxError("cancelled", "Cancelled.");
      await this.sleep(this.pollMs);
    }
  }

  async audio(id: string, signal?: AbortSignal): Promise<Blob> {
    const res = await this.send(`/audio/${id}`, undefined, signal);
    if (!res.ok) throw new LocalVoiceboxError("http", `Voicebox at ${this.host} returned HTTP ${res.status} for the audio.`, res.status);
    const blob = await res.blob();
    const type = (res.headers.get("content-type") ?? blob.type ?? "").toLowerCase();
    if (blob.size === 0) throw new LocalVoiceboxError("bad_response", `Voicebox at ${this.host} sent empty audio.`);
    if (type && !type.startsWith("audio/") && !type.startsWith("application/octet-stream")) {
      throw new LocalVoiceboxError("bad_response", `Voicebox at ${this.host} sent ${type.split(";")[0]} instead of audio.`);
    }
    if (blob.size > MAX_AUDIO_BYTES) {
      throw new LocalVoiceboxError("bad_response", `The speech is larger than ${MAX_AUDIO_BYTES / 1024 / 1024} MB. Use a shorter script.`);
    }
    return type && blob.type !== type ? new Blob([blob], { type }) : blob;
  }

  /** Generate `text` with `profile`, wait for it, and download the audio. */
  async speak(
    profile: LocalProfile,
    text: string,
    opts: { deadlineMs?: number; onState?: (state: string) => void; signal?: AbortSignal } = {},
  ): Promise<LocalSpeech> {
    const generationId = await this.generate(profile, text, opts.signal);
    await this.wait(generationId, opts.deadlineMs ?? 15 * 60_000, opts.onState, opts.signal);
    const audio = await this.audio(generationId, opts.signal);
    return { generationId, audio, filename: audioFilename(audio.type) };
  }
}
