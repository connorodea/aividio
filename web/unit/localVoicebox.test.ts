import { expect, test } from "@playwright/test";
import {
  LocalVoiceboxClient,
  LocalVoiceboxError,
  audioFilename,
  clearLocalVoicebox,
  loadLocalVoicebox,
  normalizeLocalUrl,
  parseProfiles,
  saveLocalVoicebox,
  subscribeLocalVoicebox,
  type ClientDeps,
} from "../lib/localVoicebox";

// The browser client for "Voicebox on this computer" (VS-11-006), with fetch mocked.

const BASE = "http://127.0.0.1:17493";
const ORIGIN = "https://studio.example.com";
const PROFILE = { id: "p1", name: "Morgan", language: "en" };

type Call = { url: string; init: RequestInit };
type Handler = (url: string, init: RequestInit) => Response | Promise<Response>;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

/** A fetch that answers from `routes` ("GET /health" -> handler); a normal (cors) fetch of an unknown route throws. */
function mockFetch(routes: Record<string, Handler | Handler[]>, calls: Call[] = []): typeof fetch {
  return (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    calls.push({ url, init });
    const key = `${init.method ?? "GET"} ${url.replace(BASE, "")}`;
    const route = routes[key];
    if (Array.isArray(route)) {
      const next = route.length > 1 ? route.shift()! : route[0];
      return next(url, init);
    }
    if (route) return route(url, init);
    throw new TypeError("Failed to fetch");
  }) as typeof fetch;
}

function client(fetchFn: typeof fetch, extra: ClientDeps = {}) {
  let t = 0;
  return new LocalVoiceboxClient(BASE, {
    fetch: fetchFn,
    origin: ORIGIN,
    sleep: async (ms) => {
      t += ms;
    },
    now: () => t,
    timeoutMs: 200,
    pollMs: 1000,
    ...extra,
  });
}

async function failure(p: Promise<unknown>): Promise<LocalVoiceboxError> {
  try {
    await p;
  } catch (e) {
    expect(e).toBeInstanceOf(LocalVoiceboxError);
    return e as LocalVoiceboxError;
  }
  throw new Error("expected a LocalVoiceboxError");
}

test.describe("normalizeLocalUrl", () => {
  test("keeps loopback http and strips a trailing slash", () => {
    expect(normalizeLocalUrl(" http://127.0.0.1:17493/ ")).toBe(BASE);
    expect(normalizeLocalUrl("http://localhost:17493")).toBe("http://localhost:17493");
    expect(normalizeLocalUrl("https://localhost:8443/vb/")).toBe("https://localhost:8443/vb");
  });

  test("refuses what the browser would block or what is not a server address", () => {
    expect(() => normalizeLocalUrl("127.0.0.1:17493")).toThrow("for example http://127.0.0.1:17493");
    expect(() => normalizeLocalUrl("localhost:17493")).toThrow("for example http://localhost:17493");
    expect(() => normalizeLocalUrl("ftp://127.0.0.1")).toThrow(/http:\/\/ or https:\/\//);
    expect(() => normalizeLocalUrl("not a url")).toThrow(/full address/);
    expect(() => normalizeLocalUrl("javascript:alert(1)")).toThrow(/http:\/\//);
    expect(() => normalizeLocalUrl("http://u:p@127.0.0.1:17493")).toThrow(/user name/);
    expect(() => normalizeLocalUrl("http://127.0.0.1:17493/?x=1")).toThrow(/\?/);
    // another machine: blocked by the dashboard's CSP and, from an https page, as mixed content
    expect(() => normalizeLocalUrl("http://192.168.1.20:17493")).toThrow(/127\.0\.0\.1 or localhost/);
    expect(() => normalizeLocalUrl("https://voicebox.example.com")).toThrow(/On a server/);
  });
});

test.describe("health", () => {
  test("ok", async () => {
    const calls: Call[] = [];
    const c = client(mockFetch({ "GET /health": () => json({ status: "healthy", model_loaded: true }) }, calls));
    expect(await c.health()).toEqual({ status: "healthy", modelLoaded: true });
    expect(calls[0].url).toBe(`${BASE}/health`);
    expect(calls[0].init.credentials).toBe("omit");
  });

  test("CORS blocked: the cors fetch fails but a no-cors probe gets an answer", async () => {
    const f = (async (_input: RequestInfo | URL, init: RequestInit = {}) => {
      if (init.mode === "no-cors") return new Response(null, { status: 200 });
      throw new TypeError("Failed to fetch");
    }) as typeof fetch;
    const err = await failure(client(f).health());
    expect(err.kind).toBe("cors");
    expect(err.message).toContain(`VOICEBOX_CORS_ORIGINS=${ORIGIN}`);
    expect(err.message).toContain("127.0.0.1:17493");
  });

  test("unreachable: nothing answers, and the message names the local-network prompt", async () => {
    const err = await failure(client(mockFetch({})).health());
    expect(err.kind).toBe("unreachable");
    expect(err.message).toContain("Cannot reach Voicebox at 127.0.0.1:17493");
    expect(err.message).toContain("local network");
  });

  test("bad JSON: another program on the port", async () => {
    const html = () => new Response("<html>hello</html>", { headers: { "Content-Type": "text/html" } });
    const err = await failure(client(mockFetch({ "GET /health": html })).health());
    expect(err.kind).toBe("bad_response");
    expect(err.message).toContain("not JSON");
  });

  test("JSON that is not a Voicebox /health", async () => {
    const err = await failure(client(mockFetch({ "GET /health": () => json({ ok: 1 }) })).health());
    expect(err.kind).toBe("bad_response");
  });

  test("HTTP error status is reported with its detail", async () => {
    const err = await failure(client(mockFetch({ "GET /health": () => json({ detail: "boom" }, 500) })).health());
    expect(err.kind).toBe("http");
    expect(err.status).toBe(500);
    expect(err.message).toContain("HTTP 500: boom");
  });

  test("timeout: a request that never answers is aborted", async () => {
    const hang = ((_i: RequestInfo | URL, init: RequestInit = {}) =>
      new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      })) as typeof fetch;
    const c = new LocalVoiceboxClient(BASE, { fetch: hang, origin: ORIGIN, timeoutMs: 50 });
    const err = await failure(c.health());
    expect(err.kind).toBe("timeout");
    expect(err.message).toContain("did not answer");
  });

  test("a caller's abort is a cancel, not a timeout", async () => {
    const hang = ((_i: RequestInfo | URL, init: RequestInit = {}) =>
      new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      })) as typeof fetch;
    const ctl = new AbortController();
    const p = new LocalVoiceboxClient(BASE, { fetch: hang, origin: ORIGIN, timeoutMs: 5000 }).health(ctl.signal);
    ctl.abort();
    expect((await failure(p)).kind).toBe("cancelled");
  });
});

test.describe("profiles", () => {
  test("keeps well-formed profiles only", async () => {
    const raw = [
      { id: "p1", name: " Morgan ", language: "en" },
      { id: "../etc", name: "bad" },
      { id: "p2" },
      "nope",
    ];
    const c = client(mockFetch({ "GET /profiles": () => json(raw) }));
    expect(await c.profiles()).toEqual([
      { id: "p1", name: "Morgan", language: "en" },
      { id: "p2", name: "p2", language: "en" },
    ]);
  });

  test("not a list is a bad response", async () => {
    expect(() => parseProfiles({})).toThrow();
    const err = await failure(client(mockFetch({ "GET /profiles": () => json({ items: [] }) })).profiles());
    expect(err.kind).toBe("bad_response");
  });
});

test.describe("speak", () => {
  const wav = () => new Response(new Uint8Array([82, 73, 70, 70, 1, 2, 3, 4]), { headers: { "Content-Type": "audio/wav" } });

  test("generate -> poll history -> download audio", async () => {
    const calls: Call[] = [];
    const states: string[] = [];
    const f = mockFetch(
      {
        "POST /generate": () => json({ id: "gen-1", status: "generating" }),
        "GET /history/gen-1": [() => json({ status: "loading_model" }), () => json({ status: "generating" }), () => json({ status: "completed" })],
        "GET /audio/gen-1": wav,
      },
      calls,
    );
    const out = await client(f).speak(PROFILE, "The moon pulls on the ocean.", { onState: (s) => states.push(s) });
    expect(out.generationId).toBe("gen-1");
    expect(out.filename).toBe("voiceover.wav");
    expect(out.audio.size).toBe(8);
    expect(states).toEqual(["loading_model", "generating"]);
    const gen = calls.find((c) => c.url.endsWith("/generate"))!;
    expect(JSON.parse(String(gen.init.body))).toEqual({ profile_id: "p1", text: "The moon pulls on the ocean.", language: "en" });
  });

  test("an unknown language is left to Voicebox", async () => {
    const calls: Call[] = [];
    const f = mockFetch({ "POST /generate": () => json({ id: "g2" }) }, calls);
    await client(f).generate({ ...PROFILE, language: "xx" }, "Hello there.");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ profile_id: "p1", text: "Hello there." });
  });

  test("a failed generation reports Voicebox's reason", async () => {
    const f = mockFetch({
      "POST /generate": () => json({ id: "g3" }),
      "GET /history/g3": () => json({ status: "failed", error: "CUDA out of memory" }),
    });
    const err = await failure(client(f).speak(PROFILE, "Hi there."));
    expect(err.kind).toBe("generation_failed");
    expect(err.message).toContain("CUDA out of memory");
  });

  test("a generation that never finishes times out at the deadline", async () => {
    const f = mockFetch({ "POST /generate": () => json({ id: "g4" }), "GET /history/g4": () => json({ status: "generating" }) });
    const err = await failure(client(f).speak(PROFILE, "Hi there.", { deadlineMs: 5000 }));
    expect(err.kind).toBe("timeout");
    expect(err.message).toContain("within 5 s");
  });

  test("a deleted profile says so", async () => {
    const f = mockFetch({ "POST /generate": () => json({ detail: "Profile not found" }, 404) });
    const err = await failure(client(f).speak(PROFILE, "Hi there."));
    expect(err.message).toContain('"Morgan" is no longer on this Voicebox');
  });

  test("no generation id is a bad response", async () => {
    const err = await failure(client(mockFetch({ "POST /generate": () => json({}) })).generate(PROFILE, "Hi."));
    expect(err.kind).toBe("bad_response");
  });

  test("audio that is not audio is refused", async () => {
    const f = mockFetch({
      "POST /generate": () => json({ id: "g5" }),
      "GET /history/g5": () => json({ status: "completed" }),
      "GET /audio/g5": () => new Response("<html></html>", { headers: { "Content-Type": "text/html" } }),
    });
    const err = await failure(client(f).speak(PROFILE, "Hi there."));
    expect(err.kind).toBe("bad_response");
    expect(err.message).toContain("text/html instead of audio");
  });

  test("empty audio is refused", async () => {
    const f = mockFetch({
      "POST /generate": () => json({ id: "g6" }),
      "GET /history/g6": () => json({ status: "completed" }),
      "GET /audio/g6": () => new Response(new Uint8Array(), { headers: { "Content-Type": "audio/wav" } }),
    });
    expect((await failure(client(f).speak(PROFILE, "Hi there."))).message).toContain("empty audio");
  });
});

test("audioFilename picks an extension the voiceover upload accepts", () => {
  expect(audioFilename("audio/wav")).toBe("voiceover.wav");
  expect(audioFilename("audio/x-wav")).toBe("voiceover.wav");
  expect(audioFilename("audio/mpeg")).toBe("voiceover.mp3");
  expect(audioFilename("audio/mp4; codecs=mp4a")).toBe("voiceover.m4a");
  expect(audioFilename("")).toBe("voiceover.wav");
});

test.describe("saved address", () => {
  test.beforeEach(() => {
    const store = new Map<string, string>();
    globalThis.localStorage = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
    } as unknown as Storage;
  });
  test.afterEach(() => {
    delete (globalThis as { localStorage?: Storage }).localStorage;
  });

  test("save and clear tell subscribers, and stop after unsubscribe", () => {
    const seen: (string | null)[] = [];
    const stop = subscribeLocalVoicebox(() => seen.push(loadLocalVoicebox()));
    saveLocalVoicebox(BASE);
    clearLocalVoicebox();
    stop();
    saveLocalVoicebox(BASE);
    expect(seen).toEqual([BASE, null]);
  });

  test("a storage event from another tab tells subscribers", () => {
    const target = new EventTarget();
    const add = globalThis.addEventListener;
    const remove = globalThis.removeEventListener;
    globalThis.addEventListener = target.addEventListener.bind(target) as typeof addEventListener;
    globalThis.removeEventListener = target.removeEventListener.bind(target) as typeof removeEventListener;
    try {
      let calls = 0;
      const stop = subscribeLocalVoicebox(() => calls++);
      target.dispatchEvent(new Event("storage"));
      stop();
      target.dispatchEvent(new Event("storage"));
      expect(calls).toBe(1);
    } finally {
      globalThis.addEventListener = add;
      globalThis.removeEventListener = remove;
    }
  });

  test("the snapshot is stable while nothing changes, so React does not re-render in a loop", () => {
    saveLocalVoicebox(BASE);
    expect(loadLocalVoicebox()).toBe(loadLocalVoicebox());
  });
});
