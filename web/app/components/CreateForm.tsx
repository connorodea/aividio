"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { parseRecommendation, type Recommendation, type Template } from "@/lib/templates";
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
  "What happens to your body when you stop sugar",
];

const MIN = 3;
const MAX = 500;

export function CreateForm({
  initialTemplates,
  voices = [],
  voiceboxError = null,
}: {
  initialTemplates: Template[];
  voices?: Voice[];
  voiceboxError?: string | null;
}) {
  const router = useRouter();
  const notify = useToast();
  const templates = initialTemplates.length > 0 ? initialTemplates : FALLBACK;
  const [topic, setTopic] = useState("");
  const [template, setTemplate] = useState(templates.some((t) => t.id === "bold") ? "bold" : templates[0].id);
  const [recommended, setRecommended] = useState<Recommendation | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [voice, setVoice] = useState("");
  // null = the template's pace; a number is sent as the job's speed.
  const [speed, setSpeed] = useState<number | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement>(null);
  const kokoroVoices = voices.filter((v) => v.provider !== "voicebox");
  const voiceboxVoices = voices.filter((v) => v.provider === "voicebox");
  const [busy, setBusy] = useState(false);
  const touched = useRef(false);
  const topicRef = useRef<HTMLTextAreaElement>(null);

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

  function pick(id: string) {
    touched.current = true;
    setTemplate(id);
  }

  async function preview() {
    const audio = audioRef.current;
    if (!voice || !audio) return;
    setPreviewing(true);
    setPreviewError(null);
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

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = topic.trim();
    if (trimmed.length < MIN) {
      setError(`Write at least ${MIN} characters so the script has something to work with.`);
      topicRef.current?.focus();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ topic: trimmed, template, ...(voice ? { voice } : {}), ...(speed !== null ? { speed } : {}) }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg = typeof body.error === "string" ? body.error : typeof body.detail === "string" ? body.detail : null;
        setError(
          res.status === 429
            ? (msg ?? "You have reached a limit.") + " Wait a moment, then try again."
            : (msg ?? `The server answered with error ${res.status}.`),
        );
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

  const selected = templates.find((t) => t.id === template);
  const count = topic.length;

  return (
    <form onSubmit={submit} className="space-y-10" noValidate>
      <div className="rounded-3xl bg-surface p-5 ring-1 ring-line sm:p-7">
        <label htmlFor="topic" className="block font-display text-xl font-semibold tracking-[-0.01em] sm:text-2xl">
          What&apos;s your video about?
        </label>
        <p id="topic-hint" className="mt-1 text-sm text-muted">
          One sentence is enough. We write the script, find visuals, add a voice and captions.
        </p>
        <textarea
          ref={topicRef}
          id="topic"
          required
          minLength={MIN}
          maxLength={MAX}
          rows={3}
          value={topic}
          onChange={(e) => setTopic(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) e.currentTarget.form?.requestSubmit();
          }}
          aria-describedby="topic-hint topic-count"
          aria-invalid={error ? true : undefined}
          placeholder="e.g. Why the ocean is salty"
          className="mt-4 block w-full resize-none rounded-2xl bg-sunken px-4 py-3.5 text-lg leading-relaxed text-ink placeholder:text-faint focus:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:text-xl"
        />
        <div className="-mx-5 mt-3 flex items-center gap-2 overflow-x-auto px-5 pb-1 [scrollbar-width:none] sm:mx-0 sm:flex-wrap sm:overflow-visible sm:px-0 sm:pb-0">
          <span className="mr-1 shrink-0 text-sm text-muted">Try</span>
          {EXAMPLES.map((ex) => (
            <button
              key={ex}
              type="button"
              onClick={() => applyExample(ex)}
              className="shrink-0 rounded-full bg-sunken px-3 py-1.5 text-sm text-ink/80 transition-colors hover:bg-accent hover:text-on-accent"
            >
              {ex}
            </button>
          ))}
          <span id="topic-count" className={`tabular ml-auto shrink-0 pl-2 text-xs ${count > MAX - 50 ? "text-warn" : "text-faint"}`}>
            {count}/{MAX}
          </span>
        </div>
      </div>

      <fieldset>
        <legend className="font-display text-xl font-semibold tracking-[-0.01em]">Choose a look</legend>
        <p className="mt-1 text-sm text-muted">
          {recommended ? (
            <>Recommended from your A/B tests (confidence: {recommended.confidence})</>
          ) : (
            "Caption style, pacing and voice speed. You can export other sizes later."
          )}
        </p>
        <div className="mt-5 grid max-w-[920px] grid-cols-2 gap-4 sm:grid-cols-4">
          {templates.map((t) => {
            const checked = t.id === template;
            const isRec = recommended?.template === t.id;
            return (
              <label
                key={t.id}
                data-testid={`template-${t.id}`}
                className={`group relative cursor-pointer rounded-[20px] p-2 transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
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
                <span className="mt-3 block px-1 text-[15px] font-semibold">{t.name}</span>
                {t.description ? (
                  <span id={`tpl-${t.id}-desc`} className="mt-0.5 block px-1 pb-1 text-[13px] leading-snug text-muted max-sm:line-clamp-2">
                    {t.description}
                  </span>
                ) : null}
              </label>
            );
          })}
        </div>
      </fieldset>

      <fieldset className="rounded-3xl bg-surface p-5 ring-1 ring-line sm:p-7">
        <legend className="sr-only">Voice and speed</legend>
        <p className="font-display text-xl font-semibold tracking-[-0.01em]" aria-hidden>
          Voice and speed
        </p>
        <div className="mt-4 grid max-w-[920px] gap-5 sm:grid-cols-2">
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
                disabled={voices.length === 0}
                className="block w-full rounded-xl bg-sunken px-3 py-2.5 text-[15px] text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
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
                className={`${button.secondary} shrink-0`}
              >
                {previewing ? (isVoiceboxVoice(voice) ? "Generating…" : "Loading…") : "▶ Preview"}
              </button>
            </div>
            <audio ref={audioRef} preload="none" className="hidden" onError={() => voice && setPreviewError("No preview for this voice.")} />
            <p className="mt-1.5 text-[13px] text-muted" data-testid="voice-help">
              {previewError ??
                (voices.length === 0
                  ? "This server narrates with its default voice."
                  : [
                      kokoroVoices.length ? `${kokoroVoices.length} built-in voices` : "",
                      voiceboxVoices.length ? `${voiceboxVoices.length} from your Voicebox` : "",
                    ]
                      .filter(Boolean)
                      .join(" · ") + ".")}
            </p>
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
            <label htmlFor="speed" className="block text-sm font-medium">
              Speed <span className="tabular text-muted">{speed === null ? "template pace" : `${speed.toFixed(2)}×`}</span>
            </label>
            <input
              id="speed"
              type="range"
              min={MIN_SPEED}
              max={MAX_SPEED}
              step={0.05}
              value={speed ?? 1}
              onChange={(e) => setSpeed(Number(e.target.value))}
              className="mt-3 block w-full accent-[var(--color-accent)]"
            />
            <button
              type="button"
              onClick={() => setSpeed(null)}
              disabled={speed === null}
              className="mt-1.5 text-[13px] text-muted underline-offset-4 hover:text-ink hover:underline disabled:no-underline disabled:opacity-60"
            >
              Use the template&apos;s pace
            </button>
          </div>
        </div>
      </fieldset>

      {error ? <Notice title="Video not created">{error}</Notice> : null}

      <div className="sticky bottom-0 z-10 -mx-4 border-t border-line bg-canvas/90 px-4 py-3 backdrop-blur sm:static sm:mx-0 sm:border-0 sm:bg-transparent sm:p-0 sm:backdrop-blur-none">
        <div className="flex items-center justify-between gap-4 sm:justify-start">
          <button type="submit" disabled={busy} className={`${button.primary} w-full sm:w-auto sm:min-w-48`}>
            {busy ? (
              <>
                <span aria-hidden className="size-4 animate-spin rounded-full border-2 border-current border-t-transparent" />
                Starting…
              </>
            ) : (
              <>
                <Icon name="spark" className="size-[18px]" />
                Generate video
              </>
            )}
          </button>
          <p className="hidden text-sm text-muted sm:block">
            <span className="font-medium text-ink">{selected?.name ?? "Bold"}</span> · 9:16 · 1080×1920
          </p>
        </div>
      </div>
    </form>
  );
}
