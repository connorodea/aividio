"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { CaptionFont } from "@/lib/captionFonts";
import { previewUrl, type CaptionStyleOption } from "@/lib/captionStyles";
import {
  LOCAL_VOICE_PREFIX,
  LocalVoiceboxClient,
  LocalVoiceboxError,
  isLocalVoice,
  type LocalProfile,
} from "@/lib/localVoicebox";
import { useLocalVoicebox } from "@/lib/useLocalVoicebox";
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
type Panel = "look" | "captions" | "voice" | "visuals" | "motion";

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
  // The open settings tab; the composer and the Generate button stay in view.
  const [panel, setPanel] = useState<Panel>("look");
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
  const kokoroVoices = voices.filter((v) => v.provider === "kokoro");
  const fishVoices = voices.filter((v) => v.provider === "fish_audio");
  const voiceboxVoices = voices.filter((v) => v.provider === "voicebox");
  const [busy, setBusy] = useState(false);
  const localUrl = useLocalVoicebox();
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
    if (!localUrl) return;
    const ctl = new AbortController();
    new LocalVoiceboxClient(localUrl)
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
  }, [localUrl]);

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
    <button
      type="submit"
      disabled={busy}
      className={`${button.primary} relative w-full overflow-hidden shadow-lg shadow-accent/20 transition-all hover:shadow-accent/30 active:scale-[0.99]`}
    >
      {busy ? (
        <>
          <span aria-hidden className="size-4 animate-spin rounded-full border-2 border-current border-t-transparent" />
          {relay ? "Working…" : "Starting…"}
        </>
      ) : (
        <>
          <Icon name="spark" className="size-[18px]" />
          <span>Generate video</span>
        </>
      )}
    </button>
  );

  const tabs: { id: Panel; label: string; value: string; content: ReactNode }[] = [
    {
      id: "look",
      label: "Look",
      value: selected?.name ?? "Bold",
      content: (
        <>
          <p className="mb-4 text-sm text-muted">
            {recommended ? (
              <>Recommended from your A/B tests (confidence: {recommended.confidence}).</>
            ) : (
              "Each look sets the caption style, effects and pacing. You can export other sizes later."
            )}
          </p>
          <fieldset>
            <legend className="sr-only">Choose a look</legend>
            <div className="grid grid-cols-[repeat(auto-fill,minmax(7.5rem,1fr))] gap-3.5">
              {templates.map((t) => {
                const checked = t.id === template;
                const isRec = recommended?.template === t.id;
                return (
                  <label
                    key={t.id}
                    data-testid={`template-${t.id}`}
                    className={`group relative flex flex-col justify-between cursor-pointer rounded-2xl border p-2 transition-all has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                      checked
                        ? "border-accent bg-raised/90 shadow-md ring-1 ring-accent/60"
                        : "border-line/70 bg-sunken/40 hover:border-line-strong hover:bg-raised/50"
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
                    <div>
                      <div className="relative overflow-hidden rounded-xl">
                        <TemplateFrame templateId={t.id} style={t.caption_style} text="Tides follow the moon">
                          {isRec ? (
                            <span className="absolute left-2 top-2 inline-flex items-center gap-1 rounded-full border border-accent/40 bg-accent/90 px-2 py-0.5 text-[10px] font-semibold text-on-accent shadow-sm">
                              <Icon name="spark" className="size-3" />
                              Recommended
                            </span>
                          ) : null}
                          {checked ? (
                            <span className="absolute right-2 top-2 grid size-6 place-items-center rounded-full bg-accent text-on-accent shadow-md">
                              <Icon name="check" className="size-3.5 stroke-[2.5]" />
                            </span>
                          ) : null}
                        </TemplateFrame>
                      </div>
                      <span className="mt-2.5 block px-1 text-sm font-semibold tracking-tight text-ink">{t.name}</span>
                    </div>
                    {t.description ? (
                      <span id={`tpl-${t.id}-desc`} className="mt-1 line-clamp-2 px-1 pb-1 text-xs leading-snug text-muted">
                        {t.description}
                      </span>
                    ) : null}
                  </label>
                );
              })}
            </div>
            {selected?.description ? (
              <p className="mt-3 text-xs text-muted" aria-live="polite">
                <span className="font-semibold text-ink">{selected.name}:</span> {selected.description}
              </p>
            ) : null}
          </fieldset>
        </>
      ),
    },
    ...(captionStyles.length > 0
      ? [{ id: "captions" as Panel, label: "Captions", value: captionStyles.find((c) => c.id === captionStyle)?.name ?? "Template", content: (
          <>
          {captionStyles.length > 0 ? (
            <fieldset className="rounded-xl border border-line/60 bg-sunken/40 p-4 sm:p-5">
              <legend className="sr-only">Caption style</legend>
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-xs font-semibold uppercase tracking-wider text-muted" aria-hidden>
                    Subtitle Typography & Style
                  </p>
                  <p className="mt-1 text-xs text-muted">Captions are burned into the final export. Pick a style, or keep the template&apos;s.</p>
                </div>
              </div>
              <div className="mt-4 grid grid-cols-[repeat(auto-fill,minmax(5rem,1fr))] gap-3" role="radiogroup" aria-label="Caption style">
                {[{ id: "", name: "Template", description: "The template's own captions." } as CaptionStyleOption, ...captionStyles].map((s) => {
                  const checked = captionStyle === s.id;
                  return (
                    <label
                      key={s.id || "template"}
                      data-testid={`caption-style-${s.id || "template"}`}
                      title={s.description}
                      className={`relative cursor-pointer rounded-xl border p-1.5 transition-all has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                        checked ? "border-accent bg-raised shadow-md ring-1 ring-accent/60" : "border-line/70 bg-sunken/60 hover:border-line-strong hover:bg-raised"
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
                      <span className="relative block aspect-[9/16] overflow-hidden rounded-lg bg-[radial-gradient(120%_80%_at_30%_20%,#3b4a6b_0%,#161b2b_55%,#07090f_100%)] shadow-inner">
                        {s.id ? (
                          // eslint-disable-next-line @next/next/no-img-element
                          <img src={previewUrl(s.id)} alt="" loading="lazy" className="absolute inset-0 size-full object-cover" />
                        ) : (
                          <span className="absolute inset-0 grid place-items-center font-mono text-xs font-bold text-white/80">Aa</span>
                        )}
                      </span>
                      <span className="mt-1.5 block truncate px-0.5 text-center text-xs font-medium text-ink">{s.name}</span>
                    </label>
                  );
                })}
              </div>
              <div className="mt-4 max-w-sm">
                <label htmlFor="caption-font" className="block text-xs font-semibold uppercase tracking-wider text-muted">
                  Caption font
                </label>
                <select
                  id="caption-font"
                  data-testid="caption-font"
                  value={captionFont}
                  onChange={(e) => setCaptionFont(e.target.value)}
                  disabled={fonts.length === 0 || !captionStyle}
                  className="mt-1.5 block w-full rounded-lg border border-line/80 bg-sunken px-3 py-2 text-xs text-ink focus:border-line-strong focus:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
                >
                  <option value="">Default font</option>
                  {fonts.map((f) => (
                    <option key={f.id} value={f.id}>
                      {f.name} ({f.format})
                    </option>
                  ))}
                </select>
                <p className="mt-1.5 text-xs text-muted">
                  {fonts.length === 0
                    ? "Upload your own TTF/OTF font with `video-studio fonts upload` or POST /v1/caption-fonts."
                    : captionStyle
                      ? "Your uploaded fonts."
                      : "Pick a caption style to use your own font."}
                </p>
              </div>
            </fieldset>
          ) : null}
          </>
        ) }]
      : []),
    {
      id: "voice",
      label: "Voice",
      value: voiceName,
      content: (
          <div className="grid gap-6 rounded-xl border border-line/60 bg-sunken/40 p-4 sm:grid-cols-2 sm:p-5">
            <div>
              <label htmlFor="voice" className="block text-xs font-semibold uppercase tracking-wider text-muted">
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
                  className="block h-10 w-full min-w-0 rounded-lg border border-line/80 bg-sunken px-3 text-xs text-ink focus:border-line-strong focus:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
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
                  {fishVoices.length > 0 ? (
                    <optgroup label="Fish Audio">
                      {fishVoices.map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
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
                  disabled={!voice || voice.startsWith("fish:") || previewing}
                  aria-label="Play a short preview of this voice"
                  title={voice.startsWith("fish:") ? "Fish Audio previews are unavailable" : voice ? undefined : "Pick a voice to preview it"}
                  className={`${button.secondary} h-10 shrink-0 text-xs`}
                >
                  <Icon name="play" className="size-3.5" />
                  <span>{previewing ? (isVoiceboxVoice(voice) || isLocalVoice(voice) ? "Generating…" : "Loading…") : "Preview"}</span>
                </button>
              </div>
              <audio ref={audioRef} preload="none" className="hidden" onError={() => voice && setPreviewError("No preview for this voice.")} />
              <p className="mt-2 text-xs text-muted" data-testid="voice-help" aria-live="polite">
                {previewError ??
                  (voices.length === 0 && localProfiles.length === 0
                    ? "This server narrates with its default voice."
                    : [
                        kokoroVoices.length ? `${kokoroVoices.length} built-in voices` : "",
                        fishVoices.length ? `${fishVoices.length} from Fish Audio` : "",
                        localProfiles.length ? `${localProfiles.length} on this computer` : "",
                        voiceboxVoices.length ? `${voiceboxVoices.length} from your Voicebox` : "",
                      ]
                        .filter(Boolean)
                        .join(" · ") + ".")}
              </p>
              {localError ? (
                <p className="mt-1 text-xs text-warn" data-testid="local-voicebox-unreachable">
                  Voicebox on this computer: {localError}{" "}
                  <Link href="/settings#integrations" className="font-medium underline underline-offset-4">
                    Test it in Settings
                  </Link>
                </p>
              ) : null}
              {localProfile ? (
                <p className="mt-1 text-xs text-muted" data-testid="local-voice-help">
                  Your browser sends the script to Voicebox at {localUrl?.replace(/^https?:\/\//, "")}, then uploads the
                  speech. Keep this page open until the video starts.
                </p>
              ) : null}
              {voiceboxError ? (
                <p className="mt-1 text-xs text-warn" data-testid="voicebox-unreachable">
                  Your Voicebox could not be reached, so its voices are hidden.{" "}
                  <Link href="/settings#integrations" className="font-medium underline underline-offset-4">
                    Check the connection
                  </Link>
                </p>
              ) : voiceboxVoices.length === 0 ? (
                <p className="mt-1 text-xs text-muted">
                  <Link href="/settings#integrations" className="font-medium text-ink underline underline-offset-4">
                    Use your own voices with Voicebox
                  </Link>
                </p>
              ) : null}
            </div>

            <div>
              <div className="flex items-baseline justify-between gap-3">
                <label htmlFor="speed" className="block text-xs font-semibold uppercase tracking-wider text-muted">
                  Speed
                </label>
                <span className="tabular font-mono text-xs font-semibold text-ink" aria-hidden>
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
                className="mt-3 block h-8 w-full cursor-pointer accent-[var(--color-accent)] disabled:cursor-not-allowed disabled:opacity-50"
              />
              <div className="flex justify-between font-mono text-[11px] text-faint" aria-hidden>
                <span>Slower (0.70×)</span>
                <span>Faster (1.30×)</span>
              </div>
              {localProfile ? <p className="mt-1 text-xs text-muted">Your Voicebox sets the pace of its voiceover.</p> : null}
              <button
                type="button"
                onClick={() => setSpeed(null)}
                disabled={speed === null || !!localProfile}
                className={`${button.ghost} -ml-2 mt-1.5 h-8 text-xs`}
              >
                Reset to template pace
              </button>
            </div>
          </div>
      ),
    },
    ...(visualsOptions.length > 0
      ? [{ id: "visuals" as Panel, label: "Visuals", value: visualsShown?.name ?? "Server default", content: (
          <>
          {visualsOptions.length > 0 ? (
            <fieldset className="rounded-xl border border-line/60 bg-sunken/40 p-4 sm:p-5">
              <legend className="text-xs font-semibold uppercase tracking-wider text-muted">
                Visuals
              </legend>
              <p className="mt-1 text-xs text-muted">AI images cost money per video; free stock costs nothing.</p>
              <div className="mt-3.5 grid gap-3 sm:grid-cols-2" role="radiogroup" aria-label="Visuals">
                {visualsOptions.map((o) => {
                  const checked = (visualsChoice ?? visuals.default) === o.id;
                  return (
                    <label
                      key={o.id}
                      data-testid={`visuals-${o.id}`}
                      className={`block cursor-pointer rounded-xl border p-3.5 transition-all has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                        checked ? "border-accent bg-raised shadow-md ring-1 ring-accent/60" : "border-line/70 bg-sunken/60 hover:border-line-strong hover:bg-raised"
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
                      <div className="flex items-center justify-between">
                        <span className="block text-xs font-bold text-ink">
                          {o.name}
                        </span>
                        {o.id === visuals.default ? (
                          <span className="rounded bg-sunken px-1.5 py-0.5 font-mono text-[10px] uppercase text-muted border border-line/60">
                            default
                          </span>
                        ) : null}
                      </div>
                      <span className="mt-1 block text-xs text-muted" data-testid={`visuals-${o.id}-cost`}>
                        {o.cost_note}
                      </span>
                    </label>
                  );
                })}
              </div>
            </fieldset>
          ) : null}
          </>
        ) }]
      : []),
    {
      id: "motion",
      label: "Motion",
      value: transitions.find((t) => t.id === transition)?.name ?? "Template default",
      content: (
          <fieldset className="rounded-xl border border-line/60 bg-sunken/40 p-4 sm:p-5">
            <legend className="text-xs font-semibold uppercase tracking-wider text-muted">Motion & Camera Effects</legend>
            <p className="mt-1 text-xs text-muted">Every look adds scene transitions, a colour grade and film texture. Change them here.</p>
            <div className="mt-3.5 flex flex-col gap-4 sm:flex-row sm:items-center">
              <label className="flex items-center gap-2.5 text-xs">
                <span className="font-medium text-ink">Transition</span>
                <select
                  data-testid="transition"
                  value={transition}
                  onChange={(e) => {
                    setTransition(e.target.value);
                    if (transitions.find((t) => t.id === e.target.value)?.kind === "pack") setEffects(true);
                  }}
                  className="h-9 rounded-lg border border-line/80 bg-sunken px-3 text-xs text-ink focus:border-line-strong focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {transitions.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex items-center gap-2 text-xs font-medium text-ink cursor-pointer">
                <input
                  type="checkbox"
                  data-testid="effects"
                  checked={effects}
                  disabled={packOnly}
                  onChange={(e) => setEffects(e.target.checked)}
                  className="size-4 rounded accent-[var(--color-accent)]"
                />
                <span>Film effects (grade, texture, music, sound)</span>
              </label>
            </div>
          </fieldset>
      ),
    },
  ];
  const current = tabs.some((t) => t.id === panel) ? panel : "look";

  function onTabKey(e: KeyboardEvent<HTMLButtonElement>, i: number) {
    const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    const to = step ? (i + step + tabs.length) % tabs.length : e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : -1;
    if (to < 0) return;
    e.preventDefault();
    setPanel(tabs[to].id);
    document.getElementById(`settings-tab-${tabs[to].id}`)?.focus();
  }

  return (
    <form
      onSubmit={submit}
      noValidate
      className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_280px] lg:items-start xl:grid-cols-[minmax(0,1fr)_320px] xl:gap-8"
    >
      <div className="min-w-0 space-y-6">
        <section aria-label="Your video" className="rounded-2xl border border-line bg-surface p-4 sm:p-6">
          <div className="rounded-xl border border-line/60 bg-sunken/40 p-4 sm:p-5">
            <div role="radiogroup" aria-label="Script source" className="mb-4 inline-flex rounded-lg border border-line/70 bg-sunken/90 p-1 shadow-inner">
              {(
                [
                  ["topic", "From a topic"],
                  ["script", "My own script"],
                ] as [Mode, string][]
              ).map(([id, label]) => (
                <label
                  key={id}
                  className={`cursor-pointer rounded-md px-3.5 py-1.5 text-xs font-medium transition-all has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                    mode === id ? "bg-surface text-ink shadow-sm ring-1 ring-line/80 font-semibold" : "text-muted hover:text-ink"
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

            <div className="space-y-1.5">
              <label htmlFor="topic" className="block text-xs font-semibold uppercase tracking-wider text-muted">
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
                className="block w-full resize-none rounded-xl border border-line/80 bg-sunken px-4 py-3 text-base leading-relaxed text-ink placeholder:text-faint/70 shadow-inner focus:border-line-strong focus:bg-surface focus:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-colors"
              />
            </div>
            <div className="mt-2 flex items-start justify-between gap-3">
              <p id="topic-hint" className="text-xs text-muted">
                {mode === "script"
                  ? "Shown as the title and used to search footage when a scene has no [note]."
                  : "One sentence is enough. We write the script, find visuals, add a voice and captions."}
              </p>
              <span id="topic-count" className={`tabular font-mono shrink-0 text-xs ${topic.length > MAX - 50 ? "text-warn" : "text-faint"}`}>
                {topic.length}/{MAX}
              </span>
            </div>

            {mode === "topic" ? (
              <>
              <div className="mt-3 flex items-center gap-2 overflow-x-auto pb-1 [scrollbar-width:none]">
                <span className="mr-1 shrink-0 text-xs text-muted">Try</span>
                {EXAMPLES.map((ex) => (
                  <button
                    key={ex}
                    type="button"
                    onClick={() => applyExample(ex)}
                    className="inline-flex min-h-7 shrink-0 items-center whitespace-nowrap rounded-lg border border-line/70 bg-surface/70 px-2.5 py-1 text-left text-xs text-ink/80 transition-colors hover:border-line-strong hover:bg-raised hover:text-ink shadow-sm"
                  >
                    {ex}
                  </button>
                ))}
              </div>
              <div className="mt-4 hidden items-center justify-end gap-4 lg:flex">
                <p className="whitespace-nowrap font-mono text-[11px] text-muted">⌘/Ctrl + Enter</p>
                <div className="w-52">{generate}</div>
              </div>
              <div className="mt-5 flex flex-wrap items-center gap-3 border-t border-line/60 pt-4">
                <label className="flex items-center gap-2 text-xs font-medium">
                  <span className="text-muted uppercase tracking-wider font-mono">Script style</span>
                  <select
                    data-testid="script-style"
                    value={scriptStyle}
                    onChange={(e) => setScriptStyle(e.target.value)}
                    className="h-9 rounded-lg border border-line/80 bg-sunken px-3 text-xs text-ink focus:border-line-strong focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {SCRIPT_STYLES.map(([id, name]) => (
                      <option key={id} value={id}>
                        {name}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  data-testid="write-draft"
                  onClick={writeDraft}
                  disabled={drafting || busy}
                  className={`${button.secondary} h-9 text-xs`}
                >
                  {drafting ? "Writing…" : "Write the script first"}
                </button>
                <p className="w-full text-xs text-muted">Read and edit the script before you render. Nothing is charged until you render.</p>
              </div>
              </>
            ) : (
              <div className="mt-5">
                {draftId ? (
                  <p data-testid="draft-notice" className="mb-3 rounded-lg border border-line/80 bg-raised/80 px-3.5 py-2.5 text-xs text-ink shadow-sm">
                    Your draft is ready. Edit it, then generate the video. Nothing is charged until then.
                  </p>
                ) : null}
                <div className="space-y-1.5">
                  <label htmlFor="script" className="block text-xs font-semibold uppercase tracking-wider text-muted">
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
                    className="block w-full resize-y rounded-xl border border-line/80 bg-sunken px-4 py-3 font-mono text-[13px] leading-relaxed text-ink placeholder:text-faint/60 shadow-inner focus:border-line-strong focus:bg-surface focus:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-colors"
                  />
                </div>
                <div className="mt-2 flex items-start justify-between gap-3">
                  <ul id="script-help" className="space-y-1 text-xs text-muted">
                    <li>The voice reads every word. A blank line starts a new scene.</li>
                    <li>
                      <code className="rounded border border-line/80 bg-sunken/90 px-1 py-0.5 font-mono text-[11px] text-ink">[ocean at dusk]</code> picks that scene&apos;s footage;{" "}
                      <code className="rounded border border-line/80 bg-sunken/90 px-1 py-0.5 font-mono text-[11px] text-ink">&lt;break 1s&gt;</code> adds a pause.
                    </li>
                    <li>Medical scripts are refused because they are not fact-checked. Use a topic for those.</li>
                  </ul>
                  <span id="script-count" className={`tabular font-mono shrink-0 text-xs ${script.length > SCRIPT_MAX - 200 ? "text-warn" : "text-faint"}`}>
                    {script.length}/{SCRIPT_MAX}
                  </span>
                </div>
              </div>
            )}
          </div>
          {mode === "script" ? (
            <div className="mt-4 hidden items-center justify-end gap-4 lg:flex">
              <p className="whitespace-nowrap font-mono text-[11px] text-muted">⌘/Ctrl + Enter</p>
              <div className="w-52">{generate}</div>
            </div>
          ) : null}
          {error ? (
            <div className="mt-4">
              <Notice title="Video not created">{error}</Notice>
            </div>
          ) : null}
        </section>

        <section aria-label="Video settings" className="rounded-2xl border border-line bg-surface">
          <div role="tablist" aria-label="Video settings" className="flex gap-1 overflow-x-auto border-b border-line px-2 pt-2 sm:px-3">
            {tabs.map((t, i) => {
              const on = current === t.id;
              return (
                <button
                  key={t.id}
                  id={`settings-tab-${t.id}`}
                  data-testid={`settings-tab-${t.id}`}
                  type="button"
                  role="tab"
                  aria-selected={on}
                  aria-controls={`settings-panel-${t.id}`}
                  tabIndex={on ? 0 : -1}
                  onClick={() => setPanel(t.id)}
                  onKeyDown={(e) => onTabKey(e, i)}
                  className={`-mb-px flex min-w-0 shrink-0 flex-col items-start rounded-t-lg border-b-2 px-3 py-2 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-ring ${
                    on ? "border-accent bg-raised/60 text-ink" : "border-transparent text-muted hover:bg-raised/40 hover:text-ink"
                  }`}
                >
                  <span className="text-sm font-semibold">{t.label}</span>
                  <span className="max-w-[9rem] truncate text-xs text-muted">{t.value}</span>
                </button>
              );
            })}
          </div>
          {tabs.map((t) => (
            <div
              key={t.id}
              id={`settings-panel-${t.id}`}
              role="tabpanel"
              aria-labelledby={`settings-tab-${t.id}`}
              hidden={current !== t.id}
              tabIndex={0}
              className="p-4 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-ring sm:p-6"
            >
              {t.content}
            </div>
          ))}
        </section>
      </div>

      <aside aria-labelledby="render-title" className="lg:sticky lg:top-20 lg:max-h-[calc(100dvh-6rem)] lg:overflow-y-auto">
        <div className="overflow-hidden rounded-2xl border border-line/80 bg-surface/90 shadow-xl backdrop-blur-md">
          {/* Header bar */}
          <div className="flex items-center justify-between border-b border-line/70 bg-sunken/60 px-5 py-3.5">
            <div className="flex items-center gap-2">
              <span className={`size-2 rounded-full ${busy ? "bg-accent animate-pulse" : "bg-muted/60"}`} aria-hidden />
              <h2 id="render-title" className="font-display text-sm font-semibold uppercase tracking-wider text-ink">
                Render
              </h2>
            </div>
            <span className="font-mono text-[11px] text-muted">9:16 HD</span>
          </div>

          <div className="p-5">
            {/* Monitor / Viewport Preview: shown on desktop rail, hidden on mobile */}
            <div className="relative mx-auto hidden max-w-[200px] overflow-hidden rounded-xl border border-line-strong/40 bg-sunken/80 p-2 shadow-2xl lg:block">
              {busy ? (
                <div className="absolute left-3 top-3 z-10 flex items-center gap-1.5 rounded-md bg-canvas/80 px-2 py-0.5 font-mono text-[9px] uppercase tracking-wider text-faint backdrop-blur-sm">
                  <span className="size-1.5 rounded-full bg-accent animate-pulse" />
                  Rendering
                </div>
              ) : null}
              <TemplateFrame
                templateId={template}
                style={selected?.caption_style ?? null}
                text={sampleLine(mode, topic, script)}
                className="w-full shadow-inner"
              />
            </div>

            {/* Spec breakdown */}
            <div className="mt-5 rounded-xl border border-line/60 bg-sunken/50 p-3">
              <div className="mb-2 flex items-center justify-between border-b border-line/60 pb-1.5 text-[11px] font-semibold uppercase tracking-wider text-muted font-mono">
                <span>Configuration</span>
                <span>Value</span>
              </div>
              <dl className="divide-y divide-line/40 font-mono text-xs" data-testid="render-summary">
                {summary.map(([k, v]) => (
                  <div key={k} className="flex items-baseline justify-between gap-3 py-1.5">
                    <dt className="text-muted">{k}</dt>
                    <dd className="min-w-0 truncate text-right font-medium text-ink" title={v}>
                      {v}
                    </dd>
                  </div>
                ))}
              </dl>
            </div>

            {relay ? (
              <ol className="mt-4 space-y-2 rounded-xl border border-line/60 bg-sunken/40 p-3 text-xs" data-testid="relay-progress" aria-live="polite" aria-label="Progress">
                {RELAY_STEPS.map(([id, label]) => {
                  const st = relay[id];
                  return (
                    <li key={id} data-testid={`relay-step-${id}`} data-state={st} className="flex items-start gap-2">
                      <span aria-hidden className="mt-0.5 grid size-4 shrink-0 place-items-center">
                        {st === "done" ? (
                          <Icon name="check" className="size-3.5 text-success" />
                        ) : st === "active" ? (
                          <span className="size-3 animate-spin rounded-full border-2 border-current border-t-transparent" />
                        ) : st === "failed" ? (
                          <Icon name="alert" className="size-3.5 text-danger" />
                        ) : (
                          <span className="size-1.5 rounded-full bg-faint" />
                        )}
                      </span>
                      <span className={st === "pending" ? "text-muted" : "text-ink font-medium"}>
                        {label}
                        {relayDetail[id] ? <span className="block text-[11px] text-muted">{relayDetail[id]}</span> : null}
                      </span>
                    </li>
                  );
                })}
              </ol>
            ) : null}

            {busy && relay ? (
              <button type="button" onClick={() => relayAbort.current?.abort()} className={`${button.ghost} mt-3 w-full text-xs`}>
                Cancel
              </button>
            ) : null}
          </div>
        </div>

        {/* Phones: the action stays in reach while scrolling the steps. */}
        <div className="fixed inset-x-0 bottom-0 z-20 border-t border-line/80 bg-canvas/95 px-4 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-3 backdrop-blur-lg shadow-2xl lg:hidden">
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
