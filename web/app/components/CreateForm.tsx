"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";
import type { CaptionFont } from "@/lib/captionFonts";
import { previewUrl, type CaptionStyleOption } from "@/lib/captionStyles";
import {
  LOCAL_VOICE_PREFIX,
  LocalVoiceboxClient,
  LocalVoiceboxError,
  isLocalVoice,
  loadLocalVoicebox,
  type LocalProfile,
} from "@/lib/localVoicebox";
import { parseRecommendation, type Recommendation, type Template } from "@/lib/templates";
import { UploadError, uploadFile } from "@/lib/upload";
import type { VisualsCatalog, VisualsId } from "@/lib/visuals";
import { MAX_SPEED, MIN_SPEED, isVoiceboxVoice, type Voice } from "@/lib/voices";
import { Icon } from "./Icon";
import { TemplateFrame } from "./TemplateFrame";
import { useToast } from "./Toast";
import { Notice, button } from "./ui";

const FALLBACK: Template[] = [{ id: "bold", name: "Bold", description: "", caption_style: null }];

const EXAMPLES = [
  "Why octopuses have three hearts",
  "How tides actually work",
  "3 habits that make mornings easier",
  "The 5-minute history of coffee",
];

interface Transition {
  id: string;
  kind: string;
  name: string;
}

const DEFAULT_TRANSITIONS: Transition[] = [
  { id: "auto", kind: "template", name: "Template default" },
  { id: "none", kind: "none", name: "Hard cuts" },
];

function parseTransitions(raw: unknown): Transition[] {
  if (!Array.isArray(raw)) return DEFAULT_TRANSITIONS;
  const rows = raw.filter(
    (t): t is Transition =>
      typeof t === "object" && t !== null && typeof t.id === "string" && typeof t.name === "string" && typeof t.kind === "string",
  );
  return rows.some((t) => t.id === "auto") ? rows : DEFAULT_TRANSITIONS;
}

const SCRIPT_EXAMPLE = `[ocean waves at sunset] The moon pulls on the ocean.

[earth from space] As Earth turns, coasts pass through the bulge. <break 1s> Then the water drops away.`;

// Limits from POST /v1/jobs (docs/API.md).
const MIN = 3;
const MAX = 500;
const SCRIPT_MIN = 20;
const SCRIPT_MAX = 5000;
// About 172 words per minute at 1.0× (docs/API.md `speed`).
const WPM = 172;

type Mode = "topic" | "script";

// POST /v1/drafts `style`; "" lets the writer choose.
const SCRIPT_STYLES: [string, string][] = [
  ["", "Any style"],
  ["listicle", "List"],
  ["story", "Story"],
  ["how-to", "How-to"],
  ["news", "News"],
  ["motivational", "Motivational"],
];

// "Voicebox on this computer" (VS-11-006): the browser runs these steps; the server never calls the local URL.
type RelayStep = "script" | "speech" | "upload" | "job";
type StepState = "pending" | "active" | "done" | "failed";
const RELAY_STEPS: [RelayStep, string][] = [
  ["script", "Write the script"],
  ["speech", "Make the voiceover on your Voicebox"],
  ["upload", "Upload the voiceover"],
  ["job", "Start the video"],
];
const PREVIEW_LINE = "Hi! This is how I sound narrating your video.";

class StepError extends Error {}

/** The text a caption preview shows: the first spoken words, without markup. */
function sampleLine(mode: Mode, topic: string, script: string): string {
  const raw = mode === "script" ? script.replace(/\[[^\]]*\]/g, " ").replace(/<break[^>]*>/gi, " ") : topic;
  const words = raw.trim().split(/\s+/).filter(Boolean).slice(0, 6).join(" ");
  return words || "Tides follow the moon";
}

function Step({ n, title, hint, children, id }: { n: number; title: string; hint?: ReactNode; children: ReactNode; id: string }) {
  return (
    <section aria-labelledby={`${id}-title`} className="relative sm:pl-12">
      <span
        aria-hidden
        className="tabular mb-3 grid size-8 place-items-center rounded-full bg-ink text-sm font-semibold text-canvas sm:absolute sm:left-0 sm:top-0 sm:mb-0"
      >
        {n}
      </span>
      <h2 id={`${id}-title`} className="font-display text-xl font-semibold tracking-[-0.01em]">
        <span className="sr-only">Step {n}: </span>
        {title}
      </h2>
      {hint ? <p className="mt-1 text-sm text-muted">{hint}</p> : null}
      <div className="mt-4">{children}</div>
    </section>
  );
}

export function CreateForm({
  initialTemplates,
  voices = [],
  voiceboxError = null,
  captionStyles = [],
  fonts = [],
  visuals = { default: null, options: [] },
}: {
  initialTemplates: Template[];
  voices?: Voice[];
  voiceboxError?: string | null;
  captionStyles?: CaptionStyleOption[];
  fonts?: CaptionFont[];
  visuals?: VisualsCatalog;
}) {
  const router = useRouter();
  const notify = useToast();
  const templates = initialTemplates.length > 0 ? initialTemplates : FALLBACK;
  const [mode, setMode] = useState<Mode>("topic");
  const [topic, setTopic] = useState("");
  const [script, setScript] = useState("");
  const [scriptStyle, setScriptStyle] = useState("");
  // Set after "Write the script first": the script fields then edit this draft, and Generate renders it.
  const [draftId, setDraftId] = useState<string | null>(null);
  const [drafting, setDrafting] = useState(false);
  const [template, setTemplate] = useState(templates.some((t) => t.id === "bold") ? "bold" : templates[0].id);
  const [recommended, setRecommended] = useState<Recommendation | null>(null);
  const [transitions, setTransitions] = useState<Transition[]>(DEFAULT_TRANSITIONS);
  const [transition, setTransition] = useState("auto");
  const [effects, setEffects] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [voice, setVoice] = useState("");
  // "" = the template's own captions (captions are burned in either way).
  const [captionStyle, setCaptionStyle] = useState("");
  const [captionFont, setCaptionFont] = useState("");
  // null = the template's pace; a number is sent as the job's speed.
  const [speed, setSpeed] = useState<number | null>(null);
  // null = the server's default visuals; only an explicit pick is sent with the job.
  const [visualsChoice, setVisualsChoice] = useState<VisualsId | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement>(null);
  const kokoroVoices = voices.filter((v) => v.provider !== "voicebox");
  const voiceboxVoices = voices.filter((v) => v.provider === "voicebox");
  const [busy, setBusy] = useState(false);
  const [localUrl, setLocalUrl] = useState<string | null>(null);
  const [localProfiles, setLocalProfiles] = useState<LocalProfile[]>([]);
  const [localError, setLocalError] = useState<string | null>(null);
  const [relay, setRelay] = useState<Record<RelayStep, StepState> | null>(null);
  const [relayDetail, setRelayDetail] = useState<Partial<Record<RelayStep, string>>>({});
  const relayAbort = useRef<AbortController | null>(null);
  const previews = useRef(new Map<string, string>());
  const touched = useRef(false);
  const topicRef = useRef<HTMLTextAreaElement>(null);
  const scriptRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch("/api/recommendations");
        if (!res.ok) return;
        const rec = parseRecommendation(await res.json().catch(() => null));
        if (cancelled || !rec || rec.confidence === "none") return;
        if (!templates.some((t) => t.id === rec.template)) return;
        setRecommended(rec);
        if (!touched.current) setTemplate(rec.template);
      } catch {
        // A missing recommendation never blocks creating a video.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [templates]);

  // A Voicebox on this computer: the browser lists its profiles. Nothing here reaches our server.
  useEffect(() => {
    const url = loadLocalVoicebox();
    setLocalUrl(url);
    if (!url) return;
    const ctl = new AbortController();
    new LocalVoiceboxClient(url)
      .profiles(ctl.signal)
      .then((p) => {
        setLocalProfiles(p);
        setLocalError(null);
      })
      .catch((err) => {
        if (err instanceof LocalVoiceboxError && err.kind === "cancelled") return;
        setLocalError(err instanceof Error ? err.message : "Your Voicebox could not be reached.");
      });
    return () => ctl.abort();
  }, []);

  useEffect(() => {
    const urls = previews.current;
    return () => urls.forEach((u) => URL.revokeObjectURL(u));
  }, []);

  const localProfile = isLocalVoice(voice) ? localProfiles.find((p) => p.id === voice.slice(LOCAL_VOICE_PREFIX.length)) : undefined;

  useEffect(() => {
    let cancelled = false;
    fetch("/api/transitions")
      .then((res) => (res.ok ? res.json() : null))
      .then((body) => {
        if (!cancelled && body) setTransitions(parseTransitions(body));
      })
      .catch(() => {
        // Without the list the form still offers the template default and hard cuts.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const packOnly = transitions.find((t) => t.id === transition)?.kind === "pack";

  function pick(id: string) {
    touched.current = true;
    setTemplate(id);
  }

  async function preview() {
    const audio = audioRef.current;
    if (!voice || !audio) return;
    setPreviewing(true);
    setPreviewError(null);
    if (isLocalVoice(voice)) {
      try {
        if (!localUrl || !localProfile) throw new Error("This voice is no longer on your Voicebox.");
        let src = previews.current.get(voice);
        if (!src) {
          const speech = await new LocalVoiceboxClient(localUrl).speak(localProfile, PREVIEW_LINE, { deadlineMs: 5 * 60_000 });
          src = URL.createObjectURL(speech.audio);
          previews.current.set(voice, src);
        }
        audio.src = src;
        await audio.play();
      } catch (err) {
        setPreviewError(err instanceof Error ? err.message : "Your Voicebox could not make a preview.");
      } finally {
        setPreviewing(false);
      }
      return;
    }
    audio.src = `/api/voices/${encodeURIComponent(voice)}/preview`;
    try {
      await audio.play();
    } catch {
      setPreviewError(
        isVoiceboxVoice(voice)
          ? "Your Voicebox could not make a preview. Test the connection in Settings → Integrations."
          : "The preview could not be played. Try again in a moment.",
      );
    } finally {
      setPreviewing(false);
    }
  }

  function applyExample(text: string) {
    setTopic(text);
    topicRef.current?.focus();
  }

  /** The script for review only: no job, no quota. The "My own script" fields become its editor. */
  async function writeDraft() {
    const trimmed = topic.trim();
    if (trimmed.length < MIN) {
      setError(`Write at least ${MIN} characters so the script has something to work with.`);
      topicRef.current?.focus();
      return;
    }
    setDrafting(true);
    setError(null);
    try {
      const res = await fetch("/api/drafts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ topic: trimmed, ...(scriptStyle ? { style: scriptStyle } : {}) }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok || typeof body.id !== "string") {
        setError(apiError(res.status, body));
        return;
      }
      setDraftId(body.id);
      setTopic(body.title);
      setScript(body.script);
      setMode("script");
      scriptRef.current?.focus();
    } catch {
      setError("Could not reach the server. Check your connection and try again.");
    } finally {
      setDrafting(false);
    }
  }

  /** Save the edits, then start the draft's job with the options on this form. */
  async function renderDraft(id: string, title: string, text: string, options: Record<string, unknown>): Promise<Response> {
    const saved = await fetch(`/api/drafts/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, script: text }),
    });
    if (!saved.ok) return saved;
    return fetch(`/api/drafts/${id}/render`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(options),
    });
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = topic.trim();
    const scriptText = script.trim();
    if (trimmed.length < MIN) {
      setError(
        mode === "script"
          ? `Give the video a title of at least ${MIN} characters. It is also the footage search term.`
          : `Write at least ${MIN} characters so the script has something to work with.`,
      );
      topicRef.current?.focus();
      return;
    }
    if (mode === "script" && scriptText.length < SCRIPT_MIN) {
      setError(`Write at least ${SCRIPT_MIN} characters of script, or switch to "From a topic".`);
      scriptRef.current?.focus();
      return;
    }
    if (isLocalVoice(voice)) {
      await relayJob(trimmed, mode === "script" ? scriptText : null);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const options = {
        template,
        ...(voice ? { voice } : {}),
        ...(speed !== null ? { speed } : {}),
        ...(transition !== "auto" ? { transition } : {}),
        ...(effects ? {} : { effects: false }),
        ...(captionStyle ? { caption_style: captionStyle } : {}),
        ...(captionStyle && captionFont ? { caption_font: captionFont } : {}),
        ...(visualsChoice ? { visuals: visualsChoice } : {}),
      };
      const res = draftId
        ? await renderDraft(draftId, trimmed, scriptText, options)
        : await fetch("/api/jobs", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ topic: trimmed, ...(mode === "script" ? { script: scriptText } : {}), ...options }),
          });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(apiError(res.status, body));
        return;
      }
      notify("Video queued. Rendering has started.", "success");
      if (typeof body.id === "string") router.push(`/jobs/${body.id}`);
      else router.refresh();
    } catch {
      setError("Could not reach the server. Check your connection and try again.");
    } finally {
      setBusy(false);
    }
  }

  function stepTo(step: RelayStep, state: StepState, detail?: string) {
    setRelay((r) => (r ? { ...r, [step]: state } : r));
    if (detail !== undefined) setRelayDetail((d) => ({ ...d, [step]: detail }));
  }

  /** Script from our API -> speech from the local Voicebox (browser fetch) -> voiceover upload -> job. */
  async function relayJob(title: string, ownScript: string | null) {
    if (!localUrl || !localProfile) {
      setError("This voice is no longer on your Voicebox. Pick another voice, or test the connection in Settings.");
      return;
    }
    const ctl = new AbortController();
    relayAbort.current = ctl;
    setBusy(true);
    setError(null);
    setRelayDetail({});
    setRelay({ script: "active", speech: "pending", upload: "pending", job: "pending" });
    let step: RelayStep = "script";
    try {
      const res = await fetch("/api/scripts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ topic: title, ...(ownScript ? { script: ownScript } : {}) }),
        signal: ctl.signal,
      });
      const written = await res.json().catch(() => ({}));
      if (!res.ok || typeof written.text !== "string") throw new StepError(apiError(res.status, written));
      const words = written.text.split(/\s+/).filter(Boolean).length;
      stepTo("script", "done", `${words} words`);

      step = "speech";
      stepTo("speech", "active", "Sending the script to your Voicebox…");
      const speech = await new LocalVoiceboxClient(localUrl).speak(localProfile, written.text, {
        signal: ctl.signal,
        onState: (s) => stepTo("speech", "active", s === "loading_model" ? "Voicebox is loading its model…" : "Voicebox is speaking…"),
      });
      stepTo("speech", "done", `${(speech.audio.size / 1024 / 1024).toFixed(1)} MB of audio`);

      step = "upload";
      stepTo("upload", "active", "0%");
      const file = new File([speech.audio], speech.filename, { type: speech.audio.type || "audio/wav" });
      const upload = await uploadFile(file, (sent, total) => stepTo("upload", "active", `${Math.floor((sent / total) * 100)}%`), ctl.signal);
      if (upload.status !== "ready") throw new StepError(upload.error ?? "The voiceover was not accepted.");
      stepTo("upload", "done", `${((upload.duration_ms ?? 0) / 1000).toFixed(1)} s`);

      step = "job";
      stepTo("job", "active");
      const jobRes = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          topic: title,
          template,
          voiceover_upload_id: upload.id,
          ...(transition !== "auto" ? { transition } : {}),
          ...(effects ? {} : { effects: false }),
          ...(captionStyle ? { caption_style: captionStyle } : {}),
          ...(captionStyle && captionFont ? { caption_font: captionFont } : {}),
          ...(visualsChoice ? { visuals: visualsChoice } : {}),
        }),
        signal: ctl.signal,
      });
      const job = await jobRes.json().catch(() => ({}));
      if (!jobRes.ok) throw new StepError(apiError(jobRes.status, job));
      stepTo("job", "done");
      notify("Video queued with your Voicebox voiceover.", "success");
      if (typeof job.id === "string") router.push(`/jobs/${job.id}`);
      else router.refresh();
    } catch (err) {
      const cancelled = ctl.signal.aborted || (err instanceof LocalVoiceboxError && err.kind === "cancelled");
      const msg = cancelled
        ? "Cancelled. No video was started."
        : err instanceof StepError || err instanceof LocalVoiceboxError || err instanceof UploadError
          ? err.message === "network"
            ? "The upload lost its connection. Try again."
            : err.message
          : "Could not reach the server. Check your connection and try again.";
      stepTo(step, "failed");
      setError(msg);
    } finally {
      relayAbort.current = null;
      setBusy(false);
    }
  }

  const selected = templates.find((t) => t.id === template);
  const voiceName = localProfile?.name ?? voices.find((v) => v.id === voice)?.name ?? "Server default";
  const visualsOptions = visuals.options.filter((o) => o.available);
  const visualsShown = visuals.options.find((o) => o.id === (visualsChoice ?? visuals.default));
  const scriptWords = script.replace(/\[[^\]]*\]/g, " ").replace(/<break[^>]*>/gi, " ").trim().split(/\s+/).filter(Boolean).length;
  const estSeconds = mode === "script" && scriptWords > 0 ? Math.round((scriptWords / (WPM * (speed ?? 1))) * 60) : null;

  const summary: [string, string][] = [
    ["Source", draftId ? "Drafted script, edited by you" : mode === "script" ? "Your script" : "Topic, script written for you"],
    ["Look", selected?.name ?? "Bold"],
    ["Voice", voiceName + (voice && isVoiceboxVoice(voice) ? " (Voicebox)" : localProfile ? " (this computer)" : "")],
    ["Speed", localProfile ? "Set by your Voicebox" : speed === null ? "Template pace" : `${speed.toFixed(2)}×`],
    ["Captions", captionStyles.find((c) => c.id === captionStyle)?.name ?? "Template captions"],
    ["Visuals", visualsShown?.name ?? "Server default"],
    ["Format", "9:16 · 1080×1920 MP4"],
    ...(estSeconds !== null ? ([["Length", `About ${estSeconds} s`]] as [string, string][]) : []),
  ];

  const generate = (
    <button type="submit" disabled={busy} className={`${button.primary} w-full`}>
      {busy ? (
        <>
          <span aria-hidden className="size-4 animate-spin rounded-full border-2 border-current border-t-transparent" />
          {relay ? "Working…" : "Starting…"}
        </>
      ) : (
        <>
          <Icon name="spark" className="size-[18px]" />
          Generate video
        </>
      )}
    </button>
  );

  return (
    <form onSubmit={submit} noValidate className="grid gap-10 lg:grid-cols-[minmax(0,1fr)_300px] lg:items-start">
      <div className="min-w-0 space-y-12">
        <Step n={1} id="step-content" title="What's it about?" hint="Give a topic and we write the script, or narrate your own words.">
          <div className="rounded-3xl bg-surface p-5 ring-1 ring-line sm:p-6">
            <div role="radiogroup" aria-label="Script source" className="mb-4 inline-flex rounded-xl bg-sunken p-1">
              {(
                [
                  ["topic", "From a topic"],
                  ["script", "My own script"],
                ] as [Mode, string][]
              ).map(([id, label]) => (
                <label
                  key={id}
                  className={`cursor-pointer rounded-lg px-4 py-2 text-sm font-medium transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                    mode === id ? "bg-surface text-ink shadow-sm ring-1 ring-line" : "text-muted hover:text-ink"
                  }`}
                >
                  <input
                    type="radio"
                    name="mode"
                    value={id}
                    checked={mode === id}
                    onChange={() => {
                      setMode(id);
                      setDraftId(null);
                      setError(null);
                    }}
                    className="sr-only"
                  />
                  {label}
                </label>
              ))}
            </div>

            <label htmlFor="topic" className="block text-sm font-medium">
              {mode === "script" ? "Title" : "What's your video about?"}
            </label>
            <textarea
              ref={topicRef}
              id="topic"
              required
              minLength={MIN}
              maxLength={MAX}
              rows={mode === "script" ? 1 : 3}
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) e.currentTarget.form?.requestSubmit();
              }}
              aria-describedby="topic-hint topic-count"
              aria-invalid={error && topic.trim().length < MIN ? true : undefined}
              placeholder={mode === "script" ? "e.g. How tides work" : "e.g. Why the ocean is salty"}
              className="mt-2 block w-full resize-none rounded-2xl bg-sunken px-4 py-3.5 text-lg leading-relaxed text-ink placeholder:text-faint focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <div className="mt-2 flex items-start justify-between gap-3">
              <p id="topic-hint" className="text-[13px] text-muted">
                {mode === "script"
                  ? "Shown as the title and used to search footage when a scene has no [note]."
                  : "One sentence is enough. We write the script, find visuals, add a voice and captions."}
              </p>
              <span id="topic-count" className={`tabular shrink-0 text-xs ${topic.length > MAX - 50 ? "text-warn" : "text-muted"}`}>
                {topic.length}/{MAX}
              </span>
            </div>

            {mode === "topic" ? (
              <>
              <div className="mt-4 flex flex-wrap items-center gap-2">
                <span className="mr-1 text-sm text-muted">Try</span>
                {EXAMPLES.map((ex) => (
                  <button
                    key={ex}
                    type="button"
                    onClick={() => applyExample(ex)}
                    className="min-h-8 rounded-full bg-sunken px-3 py-1.5 text-left text-sm text-ink/80 transition-colors hover:bg-accent hover:text-on-accent"
                  >
                    {ex}
                  </button>
                ))}
              </div>
              <div className="mt-5 flex flex-wrap items-center gap-3 border-t border-line pt-4">
                <label className="flex items-center gap-2 text-sm">
                  <span className="font-medium">Script style</span>
                  <select
                    data-testid="script-style"
                    value={scriptStyle}
                    onChange={(e) => setScriptStyle(e.target.value)}
                    className="rounded-xl bg-sunken px-3 py-2 text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {SCRIPT_STYLES.map(([id, name]) => (
                      <option key={id} value={id}>
                        {name}
                      </option>
                    ))}
                  </select>
                </label>
                <button type="button" data-testid="write-draft" onClick={writeDraft} disabled={drafting || busy} className={button.secondary}>
                  {drafting ? "Writing…" : "Write the script first"}
                </button>
                <p className="w-full text-[13px] text-muted">Read and edit the script before you render. Nothing is charged until you render.</p>
              </div>
              </>
            ) : (
              <div className="mt-5">
                {draftId ? (
                  <p data-testid="draft-notice" className="mb-3 rounded-xl bg-sunken px-3 py-2 text-sm">
                    Your draft is ready. Edit it, then generate the video. Nothing is charged until then.
                  </p>
                ) : null}
                <label htmlFor="script" className="block text-sm font-medium">
                  Script
                </label>
                <textarea
                  ref={scriptRef}
                  id="script"
                  data-testid="script-input"
                  rows={8}
                  maxLength={SCRIPT_MAX}
                  value={script}
                  onChange={(e) => setScript(e.target.value)}
                  aria-describedby="script-help script-count"
                  aria-invalid={error && script.trim().length < SCRIPT_MIN ? true : undefined}
                  placeholder={SCRIPT_EXAMPLE}
                  className="mt-2 block w-full resize-y rounded-2xl bg-sunken px-4 py-3.5 font-mono text-[15px] leading-relaxed text-ink placeholder:text-faint focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
                <div className="mt-2 flex items-start justify-between gap-3">
                  <ul id="script-help" className="space-y-0.5 text-[13px] text-muted">
                    <li>The voice reads every word. A blank line starts a new scene.</li>
                    <li>
                      <code className="rounded bg-sunken px-1 text-ink">[ocean at dusk]</code> picks that scene&apos;s footage;{" "}
                      <code className="rounded bg-sunken px-1 text-ink">&lt;break 1s&gt;</code> adds a pause.
                    </li>
                    <li>Medical scripts are refused because they are not fact-checked. Use a topic for those.</li>
                  </ul>
                  <span id="script-count" className={`tabular shrink-0 text-xs ${script.length > SCRIPT_MAX - 200 ? "text-warn" : "text-muted"}`}>
                    {script.length}/{SCRIPT_MAX}
                  </span>
                </div>
              </div>
            )}
          </div>
        </Step>

        <Step
          n={2}
          id="step-look"
          title="Choose a look"
          hint={
            recommended ? (
              <>Recommended from your A/B tests (confidence: {recommended.confidence}).</>
            ) : (
              "Each look sets the caption style, effects and pacing. You can export other sizes later."
            )
          }
        >
          <fieldset>
            <legend className="sr-only">Choose a look</legend>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              {templates.map((t) => {
                const checked = t.id === template;
                const isRec = recommended?.template === t.id;
                return (
                  <label
                    key={t.id}
                    data-testid={`template-${t.id}`}
                    className={`group relative cursor-pointer rounded-[18px] p-1.5 transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                      checked ? "bg-surface ring-2 ring-ink" : "ring-1 ring-transparent hover:bg-surface hover:ring-line"
                    }`}
                  >
                    <input
                      type="radio"
                      name="template"
                      value={t.id}
                      checked={checked}
                      onChange={() => pick(t.id)}
                      aria-label={t.name}
                      aria-describedby={t.description ? `tpl-${t.id}-desc` : undefined}
                      className="sr-only"
                    />
                    <TemplateFrame templateId={t.id} style={t.caption_style} text="Tides follow the moon">
                      {isRec ? (
                        <span className="absolute left-2 top-2 inline-flex items-center gap-1 rounded-full bg-accent px-2 py-0.5 text-[11px] font-semibold text-on-accent">
                          <Icon name="spark" className="size-3" />
                          Recommended
                        </span>
                      ) : null}
                      {checked ? (
                        <span className="absolute right-2 top-2 grid size-6 place-items-center rounded-full bg-white text-[#12141a] shadow">
                          <Icon name="check" className="size-4" />
                        </span>
                      ) : null}
                    </TemplateFrame>
                    <span className="mt-2 block px-1 text-[15px] font-semibold">{t.name}</span>
                    {t.description ? (
                      <span id={`tpl-${t.id}-desc`} className="mt-0.5 line-clamp-2 px-1 pb-1 text-[13px] leading-snug text-muted">
                        {t.description}
                      </span>
                    ) : null}
                  </label>
                );
              })}
            </div>
            {selected?.description ? (
              <p className="mt-3 text-sm text-muted" aria-live="polite">
                <span className="font-medium text-ink">{selected.name}:</span> {selected.description}
              </p>
            ) : null}
          </fieldset>

          <fieldset className="mt-6">
            <legend className="text-sm font-medium">Transitions and effects</legend>
            <p className="mt-1 text-sm text-muted">Every look adds scene transitions, a colour grade and film texture. Change them here.</p>
            <div className="mt-3 flex flex-col gap-4 sm:flex-row sm:items-center">
              <label className="flex items-center gap-3 text-sm">
                <span className="font-medium">Transition</span>
                <select
                  data-testid="transition"
                  value={transition}
                  onChange={(e) => {
                    setTransition(e.target.value);
                    if (transitions.find((t) => t.id === e.target.value)?.kind === "pack") setEffects(true);
                  }}
                  className="rounded-xl bg-sunken px-3 py-2 text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {transitions.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  data-testid="effects"
                  checked={effects}
                  disabled={packOnly}
                  onChange={(e) => setEffects(e.target.checked)}
                  className="size-4 accent-current"
                />
                <span>Film effects (grade, texture, music, sound)</span>
              </label>
            </div>
          </fieldset>
          {captionStyles.length > 0 ? (
            <fieldset className="mt-6 rounded-3xl bg-surface p-5 ring-1 ring-line sm:p-7">
              <legend className="sr-only">Caption style</legend>
              <p className="font-display text-xl font-semibold tracking-[-0.01em]" aria-hidden>
                Caption style
              </p>
              <p className="mt-1 text-sm text-muted">Captions are always burned in. Pick a look, or keep the template&apos;s.</p>
              <div className="mt-4 grid grid-cols-3 gap-3 sm:grid-cols-5 lg:grid-cols-7" role="radiogroup" aria-label="Caption style">
                {[{ id: "", name: "Template", description: "The template's own captions." } as CaptionStyleOption, ...captionStyles].map((s) => {
                  const checked = captionStyle === s.id;
                  return (
                    <label
                      key={s.id || "template"}
                      data-testid={`caption-style-${s.id || "template"}`}
                      title={s.description}
                      className={`relative cursor-pointer rounded-2xl p-1.5 transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                        checked ? "bg-sunken ring-2 ring-ink" : "ring-1 ring-transparent hover:bg-sunken hover:ring-line"
                      }`}
                    >
                      <input
                        type="radio"
                        name="caption-style-create"
                        value={s.id}
                        checked={checked}
                        onChange={() => setCaptionStyle(s.id)}
                        aria-label={s.name}
                        className="sr-only"
                      />
                      <span className="relative block aspect-[9/16] overflow-hidden rounded-xl bg-[radial-gradient(120%_80%_at_30%_20%,#3b4a6b_0%,#161b2b_55%,#07090f_100%)]">
                        {s.id ? (
                          // eslint-disable-next-line @next/next/no-img-element
                          <img src={previewUrl(s.id)} alt="" loading="lazy" className="absolute inset-0 size-full" />
                        ) : (
                          <span className="absolute inset-0 grid place-items-center text-[12px] text-white/80">Aa</span>
                        )}
                      </span>
                      <span className="mt-1.5 block truncate px-0.5 text-[13px] font-semibold">{s.name}</span>
                    </label>
                  );
                })}
              </div>
              <div className="mt-4 max-w-[420px]">
                <label htmlFor="caption-font" className="block text-sm font-medium">
                  Caption font
                </label>
                <select
                  id="caption-font"
                  data-testid="caption-font"
                  value={captionFont}
                  onChange={(e) => setCaptionFont(e.target.value)}
                  disabled={fonts.length === 0 || !captionStyle}
                  className="mt-2 block w-full rounded-xl bg-sunken px-3 py-2.5 text-[15px] text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
                >
                  <option value="">Default font</option>
                  {fonts.map((f) => (
                    <option key={f.id} value={f.id}>
                      {f.name} ({f.format})
                    </option>
                  ))}
                </select>
                <p className="mt-1.5 text-[13px] text-muted">
                  {fonts.length === 0
                    ? "Upload your own TTF/OTF font with `video-studio fonts upload` or POST /v1/caption-fonts."
                    : captionStyle
                      ? "Your uploaded fonts."
                      : "Pick a caption style to use your own font."}
                </p>
              </div>
            </fieldset>
          ) : null}

          {visualsOptions.length > 0 ? (
            <fieldset className="mt-6 rounded-3xl bg-surface p-5 ring-1 ring-line sm:p-7">
              <legend className="sr-only">Visuals</legend>
              <p className="font-display text-xl font-semibold tracking-[-0.01em]" aria-hidden>
                Visuals
              </p>
              <p className="mt-1 text-sm text-muted">AI images cost money per video; free stock costs nothing.</p>
              <div className="mt-4 grid gap-3 sm:grid-cols-2" role="radiogroup" aria-label="Visuals">
                {visualsOptions.map((o) => {
                  const checked = (visualsChoice ?? visuals.default) === o.id;
                  return (
                    <label
                      key={o.id}
                      data-testid={`visuals-${o.id}`}
                      className={`block cursor-pointer rounded-2xl p-4 transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                        checked ? "bg-sunken ring-2 ring-ink" : "ring-1 ring-line hover:bg-sunken"
                      }`}
                    >
                      <input
                        type="radio"
                        name="visuals-create"
                        value={o.id}
                        checked={checked}
                        onChange={() => setVisualsChoice(o.id)}
                        aria-label={o.name}
                        className="sr-only"
                      />
                      <span className="block text-[15px] font-semibold">
                        {o.name}
                        {o.id === visuals.default ? <span className="ml-2 text-[13px] font-normal text-muted">default</span> : null}
                      </span>
                      <span className="mt-1 block text-[13px] text-muted" data-testid={`visuals-${o.id}-cost`}>
                        {o.cost_note}
                      </span>
                    </label>
                  );
                })}
              </div>
            </fieldset>
          ) : null}
        </Step>

        <Step n={3} id="step-voice" title="Pick a voice">
          <div className="grid gap-6 rounded-3xl bg-surface p-5 ring-1 ring-line sm:grid-cols-2 sm:p-6">
            <div>
              <label htmlFor="voice" className="block text-sm font-medium">
                Narrator
              </label>
              <div className="mt-2 flex items-center gap-2">
                <select
                  id="voice"
                  data-testid="voice-select"
                  value={voice}
                  onChange={(e) => {
                    setVoice(e.target.value);
                    setPreviewError(null);
                  }}
                  disabled={voices.length === 0 && localProfiles.length === 0}
                  className="block h-11 w-full min-w-0 rounded-xl bg-sunken px-3 text-[15px] text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
                >
                  <option value="">Server default voice</option>
                  {kokoroVoices.length > 0 ? (
                    <optgroup label="Built-in voices">
                      {kokoroVoices.map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.name} · {v.language_name} · {v.gender}
                        </option>
                      ))}
                    </optgroup>
                  ) : null}
                  {localProfiles.length > 0 ? (
                    <optgroup label="On this computer" data-testid="local-voices">
                      {localProfiles.map((p) => (
                        <option key={p.id} value={`${LOCAL_VOICE_PREFIX}${p.id}`}>
                          {p.name} · {p.language.toUpperCase()} · this computer
                        </option>
                      ))}
                    </optgroup>
                  ) : null}
                  {voiceboxVoices.length > 0 ? (
                    <optgroup label="Your Voicebox" data-testid="voicebox-voices">
                      {voiceboxVoices.map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.name} · {v.language.toUpperCase() || "—"} · Voicebox
                        </option>
                      ))}
                    </optgroup>
                  ) : null}
                </select>
                <button
                  type="button"
                  data-testid="voice-preview"
                  onClick={preview}
                  disabled={!voice || previewing}
                  aria-label="Play a short preview of this voice"
                  title={voice ? undefined : "Pick a voice to preview it"}
                  className={`${button.secondary} h-11 shrink-0`}
                >
                  <Icon name="play" className="size-4" />
                  {previewing ? (isVoiceboxVoice(voice) || isLocalVoice(voice) ? "Generating…" : "Loading…") : "Preview"}
                </button>
              </div>
              <audio ref={audioRef} preload="none" className="hidden" onError={() => voice && setPreviewError("No preview for this voice.")} />
              <p className="mt-2 text-[13px] text-muted" data-testid="voice-help" aria-live="polite">
                {previewError ??
                  (voices.length === 0 && localProfiles.length === 0
                    ? "This server narrates with its default voice."
                    : [
                        kokoroVoices.length ? `${kokoroVoices.length} built-in voices` : "",
                        localProfiles.length ? `${localProfiles.length} on this computer` : "",
                        voiceboxVoices.length ? `${voiceboxVoices.length} from your Voicebox` : "",
                      ]
                        .filter(Boolean)
                        .join(" · ") + ".")}
              </p>
              {localError ? (
                <p className="mt-1 text-[13px] text-warn" data-testid="local-voicebox-unreachable">
                  Voicebox on this computer: {localError}{" "}
                  <Link href="/settings#integrations" className="font-medium underline underline-offset-4">
                    Test it in Settings
                  </Link>
                </p>
              ) : null}
              {localProfile ? (
                <p className="mt-1 text-[13px] text-muted" data-testid="local-voice-help">
                  Your browser sends the script to Voicebox at {localUrl?.replace(/^https?:\/\//, "")}, then uploads the
                  speech. Keep this page open until the video starts.
                </p>
              ) : null}
              {voiceboxError ? (
                <p className="mt-1 text-[13px] text-warn" data-testid="voicebox-unreachable">
                  Your Voicebox could not be reached, so its voices are hidden.{" "}
                  <Link href="/settings#integrations" className="font-medium underline underline-offset-4">
                    Check the connection
                  </Link>
                </p>
              ) : voiceboxVoices.length === 0 ? (
                <p className="mt-1 text-[13px] text-muted">
                  <Link href="/settings#integrations" className="font-medium text-ink underline underline-offset-4">
                    Use your own voices with Voicebox
                  </Link>
                </p>
              ) : null}
            </div>
            <div>
              <div className="flex items-baseline justify-between gap-3">
                <label htmlFor="speed" className="block text-sm font-medium">
                  Speed
                </label>
                <span className="tabular text-sm text-muted" aria-hidden>
                  {speed === null ? "Template pace" : `${speed.toFixed(2)}×`}
                </span>
              </div>
              <input
                id="speed"
                type="range"
                min={MIN_SPEED}
                max={MAX_SPEED}
                step={0.05}
                value={speed ?? 1}
                aria-valuetext={speed === null ? "Template pace" : `${speed.toFixed(2)} times`}
                onChange={(e) => setSpeed(Number(e.target.value))}
                disabled={!!localProfile}
                className="mt-2 block h-11 w-full cursor-pointer accent-[var(--color-accent)] disabled:cursor-not-allowed disabled:opacity-50"
              />
              <div className="flex justify-between text-xs text-muted" aria-hidden>
                <span>Slower</span>
                <span>Faster</span>
              </div>
              {localProfile ? <p className="mt-1 text-[13px] text-muted">Your Voicebox sets the pace of its voiceover.</p> : null}
              <button
                type="button"
                onClick={() => setSpeed(null)}
                disabled={speed === null || !!localProfile}
                className={`${button.ghost} -ml-3 mt-1 h-9`}
              >
                Use the template&apos;s pace
              </button>
            </div>
          </div>
        </Step>
      </div>

      {/* Render rail: the chosen look with the first words as its caption, a summary, one action. */}
      <aside aria-labelledby="render-title" className="lg:sticky lg:top-24">
        <div className="rounded-3xl bg-surface p-5 ring-1 ring-line">
          <h2 id="render-title" className="font-display text-xl font-semibold tracking-[-0.01em]">
            <span className="tabular mr-2 inline-grid size-8 place-items-center rounded-full bg-accent align-middle text-sm text-on-accent" aria-hidden>
              4
            </span>
            Render
          </h2>
          <TemplateFrame
            templateId={template}
            style={selected?.caption_style ?? null}
            text={sampleLine(mode, topic, script)}
            className="mx-auto mt-4 hidden max-w-[200px] shadow-lg shadow-black/15 lg:block"
          />
          <dl className="mt-4 divide-y divide-line text-sm" data-testid="render-summary">
            {summary.map(([k, v]) => (
              <div key={k} className="flex items-baseline justify-between gap-3 py-2">
                <dt className="text-muted">{k}</dt>
                <dd className="min-w-0 truncate text-right font-medium" title={v}>
                  {v}
                </dd>
              </div>
            ))}
          </dl>
          {relay ? (
            <ol className="mt-4 space-y-2 text-sm" data-testid="relay-progress" aria-live="polite" aria-label="Progress">
              {RELAY_STEPS.map(([id, label]) => {
                const st = relay[id];
                return (
                  <li key={id} data-testid={`relay-step-${id}`} data-state={st} className="flex items-start gap-2">
                    <span aria-hidden className="mt-0.5 grid size-4 shrink-0 place-items-center">
                      {st === "done" ? (
                        <Icon name="check" className="size-4 text-success" />
                      ) : st === "active" ? (
                        <span className="size-3.5 animate-spin rounded-full border-2 border-current border-t-transparent" />
                      ) : st === "failed" ? (
                        <Icon name="alert" className="size-4 text-danger" />
                      ) : (
                        <span className="size-2 rounded-full bg-faint" />
                      )}
                    </span>
                    <span className={st === "pending" ? "text-muted" : ""}>
                      {label}
                      {relayDetail[id] ? <span className="block text-xs text-muted">{relayDetail[id]}</span> : null}
                    </span>
                  </li>
                );
              })}
            </ol>
          ) : null}
          {busy && relay ? (
            <button type="button" onClick={() => relayAbort.current?.abort()} className={`${button.ghost} mt-2 w-full`}>
              Cancel
            </button>
          ) : null}
          {error ? (
            <div className="mt-4">
              <Notice title="Video not created">{error}</Notice>
            </div>
          ) : null}
          <div className="mt-4 hidden lg:block">{generate}</div>
          <p className="mt-2 hidden text-center text-xs text-muted lg:block">⌘/Ctrl + Enter also starts it</p>
        </div>
        {/* Phones: the action stays in reach while scrolling the steps. */}
        <div className="fixed inset-x-0 bottom-0 z-20 border-t border-line bg-canvas/95 px-4 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-3 backdrop-blur lg:hidden">
          {generate}
        </div>
      </aside>
    </form>
  );
}

/** The API's own reason when it gave one (`detail` string, or the first 422 item), else a plain status line. */
export function apiError(status: number, body: unknown): string {
  const b = (body ?? {}) as { error?: unknown; detail?: unknown };
  let msg: string | null = typeof b.error === "string" ? b.error : typeof b.detail === "string" ? b.detail : null;
  if (!msg && Array.isArray(b.detail) && b.detail.length > 0) {
    const first = b.detail[0] as { msg?: unknown; loc?: unknown };
    const field = Array.isArray(first.loc) ? first.loc[first.loc.length - 1] : null;
    if (typeof first.msg === "string") msg = field ? `${String(field)}: ${first.msg.replace(/^Value error, /, "")}` : first.msg;
  }
  if (status === 429 && msg === "concurrency limit reached")
    return "Your plan's limit of videos are already queued or rendering. Wait for one to finish, or cancel one on the Jobs page, then try again.";
  if (status === 429) return (msg ? `${msg.replace(/\.$/, "")}.` : "You have reached a limit.") + " Wait a moment, then try again.";
  if (status === 503) return (msg ?? "A service is down.") + " Try again in a minute.";
  return msg ?? `The server answered with error ${status}.`;
}
