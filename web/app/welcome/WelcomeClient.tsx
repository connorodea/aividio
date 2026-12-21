"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Icon } from "../components/Icon";
import { TemplateFrame } from "../components/TemplateFrame";

interface AccountSummary {
  email: string | null;
  plan: string;
  active: boolean;
  magicLinkSent?: boolean;
}

interface StyleOption {
  id: string;
  name: string;
  tagline: string;
  captionStyle: {
    font_size: number;
    text_color: string;
    stroke_color: string;
    stroke_width: number;
    box_color: string | null;
    max_width_ratio: number;
    y_ratio: number;
  };
}

interface JobRecord {
  id: string;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  stage?: string | null;
  progress?: number | null;
  error?: string | null;
  duration_seconds?: number | null;
}

const STARTER_TOPICS = [
  "3 habits that make mornings effortless",
  "How ocean tides actually work in 45 seconds",
  "Why octopuses have three hearts and blue blood",
  "The 60-second history of espresso",
];

const FIRST_RUN_STYLES: StyleOption[] = [
  {
    id: "bold",
    name: "Bold",
    tagline: "High-contrast viral captions",
    captionStyle: {
      font_size: 68,
      text_color: "#FFFFFF",
      stroke_color: "#000000",
      stroke_width: 6,
      box_color: "#000000A0",
      max_width_ratio: 0.86,
      y_ratio: 0.72,
    },
  },
  {
    id: "calm",
    name: "Calm",
    tagline: "Warm editorial pacing",
    captionStyle: {
      font_size: 60,
      text_color: "#F5F5F0",
      stroke_color: "#000000",
      stroke_width: 4,
      box_color: "#00000066",
      max_width_ratio: 0.86,
      y_ratio: 0.76,
    },
  },
  {
    id: "minimal",
    name: "Minimal",
    tagline: "Clean modern typography",
    captionStyle: {
      font_size: 62,
      text_color: "#9BC8FF",
      stroke_color: "#0B0C0E",
      stroke_width: 5,
      box_color: "#0B0C0EB8",
      max_width_ratio: 0.88,
      y_ratio: 0.74,
    },
  },
  {
    id: "cinematic",
    name: "Cinematic",
    tagline: "Widescreen mood in 9:16",
    captionStyle: {
      font_size: 58,
      text_color: "#F8F3E6",
      stroke_color: "#000000",
      stroke_width: 4,
      box_color: "#00000088",
      max_width_ratio: 0.86,
      y_ratio: 0.78,
    },
  },
];

function previewWords(topic: string): string {
  const words = topic.trim().split(/\s+/).filter(Boolean).slice(0, 6).join(" ");
  return words || "3 habits that make mornings effortless";
}

function stageLabel(job: JobRecord | null): string {
  if (!job) return "Starting render…";
  if (job.status === "succeeded") return "Video ready";
  if (job.status === "failed") return job.error || "Render failed";
  const stage = (job.stage || "").toLowerCase();
  if (stage.includes("script")) return "Writing your short script…";
  if (stage.includes("tts") || stage.includes("audio") || stage.includes("voice")) return "Generating narration…";
  if (stage.includes("caption") || stage.includes("align")) return "Timing word-level captions…";
  if (stage.includes("render") || stage.includes("encode")) return "Rendering 1080×1920 MP4…";
  return job.status === "running" ? "Rendering your first short…" : "Queued for rendering…";
}

export function WelcomeClient({
  checkoutId,
  initialAccount,
}: {
  checkoutId: string;
  initialAccount: AccountSummary | null;
}) {
  const [authState, setAuthState] = useState<"verifying" | "ready" | "error">(
    checkoutId ? "verifying" : initialAccount?.active ? "ready" : "error",
  );
  const [authError, setAuthError] = useState<string | null>(
    !checkoutId && !initialAccount?.active ? "Complete checkout or sign in with a magic link to enter." : null,
  );
  const [account, setAccount] = useState<AccountSummary | null>(initialAccount);

  // 3-step guided first run
  const [step, setStep] = useState<1 | 2 | 3>(1);
  const [topic, setTopic] = useState(STARTER_TOPICS[0]);
  const [templateId, setTemplateId] = useState<string>("bold");
  const [submitting, setSubmitting] = useState(false);
  const [renderError, setRenderError] = useState<string | null>(null);
  const [job, setJob] = useState<JobRecord | null>(null);
  const [videoUrl, setVideoUrl] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  // Exchange Polar checkout_id for an instant passwordless session cookie.
  useEffect(() => {
    if (!checkoutId) return;
    let cancelled = false;
    async function exchange() {
      for (let attempt = 0; attempt < 6 && !cancelled; attempt++) {
        try {
          const res = await fetch("/api/auth/welcome", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ checkout_id: checkoutId }),
          });
          const body = (await res.json().catch(() => ({}))) as {
            ok?: boolean;
            email?: string | null;
            plan?: string;
            active?: boolean;
            magic_link_sent?: boolean;
            error?: string;
          };
          if (res.ok) {
            if (!cancelled) {
              setAccount({
                email: typeof body.email === "string" ? body.email : null,
                plan: typeof body.plan === "string" ? body.plan : "pro",
                active: body.active !== false,
                magicLinkSent: body.magic_link_sent === true,
              });
              setAuthState("ready");
            }
            return;
          }
          if (res.status === 402 && attempt < 5) {
            await new Promise((r) => setTimeout(r, 1500));
            continue;
          }
          if (!cancelled) {
            setAuthError(typeof body.error === "string" ? body.error : "Could not verify Polar checkout.");
            setAuthState("error");
          }
          return;
        } catch {
          if (attempt < 5) {
            await new Promise((r) => setTimeout(r, 1500));
            continue;
          }
          if (!cancelled) {
            setAuthError("Could not reach the AIVIDIO API to confirm your checkout.");
            setAuthState("error");
          }
          return;
        }
      }
    }
    void exchange();
    return () => {
      cancelled = true;
    };
  }, [checkoutId]);

  // Poll render progress during Step 3 until the MP4 is ready.
  useEffect(() => {
    if (!job || job.status === "succeeded" || job.status === "failed" || job.status === "cancelled") {
      return;
    }
    let cancelled = false;
    const jobId = job.id;
    async function pollJob() {
      while (!cancelled) {
        await new Promise((r) => setTimeout(r, 1500));
        if (cancelled) return;
        try {
          const res = await fetch(`/api/jobs/${jobId}`, { cache: "no-store" });
          if (!res.ok) continue;
          const next = (await res.json()) as JobRecord;
          if (cancelled) return;
          setJob(next);
          if (next.status === "succeeded") {
            const filesRes = await fetch(`/api/jobs/${jobId}/files`, { cache: "no-store" });
            if (filesRes.ok) {
              const filesBody = (await filesRes.json()) as { files?: Record<string, string> };
              const mp4 = filesBody.files?.["final.mp4"] ?? Object.values(filesBody.files ?? {})[0] ?? null;
              if (!cancelled) setVideoUrl(mp4);
            }
            return;
          }
          if (next.status === "failed" || next.status === "cancelled") {
            return;
          }
        } catch {
          // transient error, keep polling
        }
      }
    }
    void pollJob();
    return () => {
      cancelled = true;
    };
  }, [job]);

  async function startFirstRender() {
    const cleanTopic = topic.trim();
    if (cleanTopic.length < 3) {
      setRenderError("Describe your video in at least 3 characters.");
      return;
    }
    setSubmitting(true);
    setRenderError(null);
    setVideoUrl(null);
    setStep(3);
    try {
      // Draft/free-tier safe defaults: uses stock/procedural visuals (no extra paid AI model spend).
      const res = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          topic: cleanTopic,
          template: templateId,
          visuals: "stock",
        }),
      });
      const body = (await res.json().catch(() => ({}))) as JobRecord & { detail?: string; error?: string };
      if (!res.ok) {
        setRenderError(
          typeof body.error === "string"
            ? body.error
            : typeof body.detail === "string"
              ? body.detail
              : `Render could not start (${res.status})`,
        );
        return;
      }
      setJob(body);
      if (body.status === "succeeded") {
        const filesRes = await fetch(`/api/jobs/${body.id}/files`, { cache: "no-store" });
        if (filesRes.ok) {
          const filesBody = (await filesRes.json()) as { files?: Record<string, string> };
          const mp4 = filesBody.files?.["final.mp4"] ?? Object.values(filesBody.files ?? {})[0] ?? null;
          setVideoUrl(mp4);
        }
      }
    } catch {
      setRenderError("API unreachable while starting render.");
    } finally {
      setSubmitting(false);
    }
  }

  async function copyShareLink() {
    const shareTarget = videoUrl ?? (job ? `${window.location.origin}/jobs/${job.id}` : window.location.origin);
    try {
      await navigator.clipboard.writeText(shareTarget);
      setCopied(true);
      setTimeout(() => setCopied(false), 2500);
    } catch {
      setCopied(false);
    }
  }

  if (authState === "verifying") {
    return (
      <section className="mx-auto max-w-xl rounded-3xl border border-[#2a2e36] bg-[#14161a] p-8 text-center">
        <div className="mx-auto grid size-12 place-items-center rounded-2xl bg-[#202c52] text-[#9bc8ff]">
          <Icon name="check" className="size-6 animate-pulse" />
        </div>
        <h1 className="mt-5 font-display text-2xl font-semibold text-white">Activating your AIVIDIO workspace…</h1>
        <p className="mt-2 text-sm text-[#adb2bd]">
          Verifying your Polar checkout and opening instant passwordless access.
        </p>
      </section>
    );
  }

  if (authState === "error") {
    return (
      <section className="mx-auto max-w-xl rounded-3xl border border-[#2a2e36] bg-[#14161a] p-8 text-center">
        <div className="mx-auto grid size-12 place-items-center rounded-2xl bg-[#3c1d24] text-[#ff8891]">
          <Icon name="alert" className="size-6" />
        </div>
        <h1 className="mt-5 font-display text-2xl font-semibold text-white">We couldn&apos;t confirm that session</h1>
        <p className="mt-2 text-sm text-[#adb2bd]">{authError}</p>
        <div className="mt-6 flex flex-wrap justify-center gap-3">
          <Link
            href="/pricing"
            className="inline-flex h-11 items-center justify-center rounded-xl bg-[#9bc8ff] px-5 text-sm font-semibold text-[#111c42] hover:bg-[#c2dcff]"
          >
            Back to pricing
          </Link>
          <Link
            href="/login"
            className="inline-flex h-11 items-center justify-center rounded-xl bg-[#1b1e23] px-5 text-sm font-semibold text-white ring-1 ring-[#667184] hover:bg-[#252932]"
          >
            Sign in with magic link
          </Link>
        </div>
      </section>
    );
  }

  const chosenStyle = FIRST_RUN_STYLES.find((s) => s.id === templateId) ?? FIRST_RUN_STYLES[0];
  const isSucceeded = job?.status === "succeeded";

  return (
    <div className="space-y-8">
      {/* "You're in" hero header */}
      <section className="rounded-3xl border border-[#6fdeb1]/30 bg-gradient-to-br from-[#123327] via-[#14161a] to-[#14161a] p-6 sm:p-8">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-2">
            <div className="inline-flex items-center gap-2 rounded-full bg-[#123327] px-3 py-1 text-xs font-semibold text-[#6fdeb1] ring-1 ring-[#6fdeb1]/40">
              <Icon name="check" className="size-3.5" />
              <span>Instant access active · {account?.plan?.toUpperCase() ?? "PRO"} plan</span>
            </div>
            <h1 className="font-display text-3xl font-semibold tracking-tight text-white sm:text-4xl">
              You&apos;re in. Let&apos;s render your first short.
            </h1>
            <p className="max-w-2xl text-sm text-[#d5d9e2]">
              {account?.email
                ? `Signed in as ${account.email}. We also sent a one-click magic sign-in link to your inbox for next time — no password needed.`
                : "Your workspace is ready with zero password setup. Complete the 3 quick steps below to produce your first sample MP4 in under two minutes."}
            </p>
          </div>
          <Link
            href="/"
            className="inline-flex h-10 items-center justify-center rounded-xl bg-[#1b1e23] px-4 text-sm font-medium text-white ring-1 ring-[#2a2e36] hover:bg-[#252932]"
          >
            Open full studio
          </Link>
        </div>

        {/* 3-step stepper */}
        <ol aria-label="First video steps" className="mt-6 grid gap-2 sm:grid-cols-3">
          {[
            { num: 1 as const, label: "Describe a video" },
            { num: 2 as const, label: "Pick a style" },
            { num: 3 as const, label: "Render & share" },
          ].map((item) => {
            const active = step === item.num;
            const complete = step > item.num || (item.num === 3 && isSucceeded);
            return (
              <li
                key={item.num}
                className={`flex items-center gap-3 rounded-xl border px-3.5 py-2.5 text-sm ${
                  active
                    ? "border-[#9bc8ff] bg-[#172544]/70 text-white"
                    : complete
                      ? "border-[#6fdeb1]/40 bg-[#123327]/50 text-[#6fdeb1]"
                      : "border-[#2a2e36] bg-[#101216] text-[#9299a7]"
                }`}
              >
                <span className="grid size-6 shrink-0 place-items-center rounded-full bg-white/10 font-mono text-xs font-semibold">
                  {complete ? "✓" : item.num}
                </span>
                <span className="font-medium">{item.label}</span>
              </li>
            );
          })}
        </ol>
      </section>

      {/* Step 1: Describe a video */}
      {step === 1 ? (
        <section
          aria-labelledby="step1-heading"
          className="rounded-3xl border border-[#2a2e36] bg-[#14161a] p-6 sm:p-8"
        >
          <p className="font-mono text-xs font-semibold uppercase tracking-[0.14em] text-[#9bc8ff]">Step 1 of 3</p>
          <h2 id="step1-heading" className="mt-1 font-display text-2xl font-semibold text-white">
            Describe your first short
          </h2>
          <p className="mt-1.5 text-sm text-[#adb2bd]">
            Enter any topic or pick a starter below. Uses draft-safe stock &amp; procedural visuals with zero extra
            model spend.
          </p>

          <div className="mt-5">
            <label htmlFor="welcome-topic" className="block text-sm font-medium text-[#e4e7ee]">
              Video topic
            </label>
            <textarea
              id="welcome-topic"
              rows={3}
              maxLength={500}
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
              placeholder="What should your first 9:16 video explain?"
              className="mt-2 w-full rounded-xl border border-[#2a2e36] bg-[#0b0c0e] px-4 py-3 text-sm text-white placeholder:text-[#646b78] focus:border-[#9bc8ff] focus:outline-none"
            />
          </div>

          <div className="mt-4 flex flex-wrap gap-2">
            {STARTER_TOPICS.map((prompt) => (
              <button
                key={prompt}
                type="button"
                onClick={() => setTopic(prompt)}
                className={`rounded-full border px-3 py-1.5 text-xs font-medium transition-colors ${
                  topic === prompt
                    ? "border-[#9bc8ff] bg-[#172544] text-white"
                    : "border-[#2a2e36] bg-[#101216] text-[#adb2bd] hover:border-[#667184] hover:text-white"
                }`}
              >
                {prompt}
              </button>
            ))}
          </div>

          <div className="mt-6 flex justify-end">
            <button
              type="button"
              disabled={topic.trim().length < 3}
              onClick={() => setStep(2)}
              className="inline-flex h-11 items-center justify-center gap-2 rounded-xl bg-[#9bc8ff] px-6 text-sm font-semibold text-[#111c42] hover:bg-[#c2dcff] disabled:opacity-50"
            >
              Next: Pick a style →
            </button>
          </div>
        </section>
      ) : null}

      {/* Step 2: Pick a style */}
      {step === 2 ? (
        <section
          aria-labelledby="step2-heading"
          className="rounded-3xl border border-[#2a2e36] bg-[#14161a] p-6 sm:p-8"
        >
          <p className="font-mono text-xs font-semibold uppercase tracking-[0.14em] text-[#9bc8ff]">Step 2 of 3</p>
          <h2 id="step2-heading" className="mt-1 font-display text-2xl font-semibold text-white">
            Pick a caption &amp; visual style
          </h2>
          <p className="mt-1.5 text-sm text-[#adb2bd]">
            Live 9:16 preview of your topic: <strong className="text-white">&ldquo;{previewWords(topic)}&rdquo;</strong>
          </p>

          <div role="radiogroup" aria-label="Video visual style" className="mt-6 grid grid-cols-2 gap-4 lg:grid-cols-4">
            {FIRST_RUN_STYLES.map((opt) => {
              const selected = opt.id === templateId;
              return (
                <button
                  key={opt.id}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  onClick={() => setTemplateId(opt.id)}
                  className={`flex flex-col rounded-2xl border p-3 text-left transition-all focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#a0b5ff] ${
                    selected
                      ? "border-[#9bc8ff] bg-[#172544]/70 ring-1 ring-[#9bc8ff]"
                      : "border-[#2a2e36] bg-[#101216] hover:border-[#667184]"
                  }`}
                >
                  <TemplateFrame
                    templateId={opt.id}
                    style={opt.captionStyle}
                    text={previewWords(topic)}
                    className="ring-1 ring-white/10"
                  />
                  <span className="mt-3 text-sm font-semibold text-white">{opt.name}</span>
                  <span className="text-xs text-[#9299a7]">{opt.tagline}</span>
                </button>
              );
            })}
          </div>

          <div className="mt-6 flex flex-wrap items-center justify-between gap-3">
            <button
              type="button"
              onClick={() => setStep(1)}
              className="inline-flex h-11 items-center justify-center rounded-xl px-4 text-sm font-medium text-[#adb2bd] hover:bg-[#1b1e23] hover:text-white"
            >
              ← Back
            </button>
            <button
              type="button"
              disabled={submitting}
              onClick={() => void startFirstRender()}
              className="inline-flex h-11 items-center justify-center gap-2 rounded-xl bg-[#9bc8ff] px-6 text-sm font-semibold text-[#111c42] hover:bg-[#c2dcff] disabled:opacity-50"
            >
              {submitting ? "Starting render…" : `Render ${chosenStyle.name} short →`}
            </button>
          </div>
        </section>
      ) : null}

      {/* Step 3: Render progress -> Share / Download */}
      {step === 3 ? (
        <section
          aria-labelledby="step3-heading"
          className="rounded-3xl border border-[#2a2e36] bg-[#14161a] p-6 sm:p-8"
        >
          <p className="font-mono text-xs font-semibold uppercase tracking-[0.14em] text-[#9bc8ff]">Step 3 of 3</p>
          <h2 id="step3-heading" className="mt-1 font-display text-2xl font-semibold text-white">
            {isSucceeded ? "Your first short is ready" : "Rendering your sample video"}
          </h2>

          {renderError ? (
            <div
              role="alert"
              className="mt-4 flex items-center gap-2.5 rounded-xl border border-[#ff8891]/35 bg-[#3c1d24] px-4 py-3 text-sm text-[#ff8891]"
            >
              <Icon name="alert" className="size-4 shrink-0" />
              <span>{renderError}</span>
            </div>
          ) : null}

          {!isSucceeded ? (
            <div className="mt-6 space-y-5" role="status" aria-live="polite">
              <div className="flex items-center justify-between text-sm">
                <span className="font-medium text-white">{stageLabel(job)}</span>
                <span className="font-mono text-xs text-[#9299a7]">
                  {typeof job?.progress === "number" ? `${Math.round(job.progress)}%` : job?.status ?? "starting"}
                </span>
              </div>
              <div className="h-2.5 w-full overflow-hidden rounded-full bg-[#1b1e23]">
                <div
                  className="h-full rounded-full bg-[#9bc8ff] transition-all duration-500"
                  style={{
                    width: `${
                      typeof job?.progress === "number"
                        ? Math.max(12, Math.min(100, job.progress))
                        : job?.status === "running"
                          ? 62
                          : 22
                    }%`,
                  }}
                />
              </div>
              <p className="text-xs text-[#9299a7]">
                Topic: &ldquo;{topic}&rdquo; · Style: {chosenStyle.name} · 1080×1920 9:16 MP4
              </p>

              {(job?.status === "failed" || renderError) ? (
                <div className="flex gap-3 pt-2">
                  <button
                    type="button"
                    onClick={() => void startFirstRender()}
                    className="inline-flex h-10 items-center justify-center rounded-xl bg-[#9bc8ff] px-4 text-sm font-semibold text-[#111c42]"
                  >
                    Retry render
                  </button>
                  <button
                    type="button"
                    onClick={() => setStep(2)}
                    className="inline-flex h-10 items-center justify-center rounded-xl bg-[#1b1e23] px-4 text-sm font-medium text-white ring-1 ring-[#2a2e36]"
                  >
                    Change style
                  </button>
                </div>
              ) : null}
            </div>
          ) : (
            <div className="mt-6 grid gap-6 md:grid-cols-[240px_1fr] md:items-start">
              <div className="mx-auto w-full max-w-[240px] overflow-hidden rounded-2xl border border-[#2a2e36] bg-black">
                {videoUrl ? (
                  <video
                    src={videoUrl}
                    controls
                    playsInline
                    className="aspect-[9/16] w-full object-cover"
                  />
                ) : (
                  <TemplateFrame
                    templateId={chosenStyle.id}
                    style={chosenStyle.captionStyle}
                    text={previewWords(topic)}
                  />
                )}
              </div>

              <div className="space-y-4">
                <div className="inline-flex items-center gap-2 rounded-full bg-[#123327] px-3 py-1 text-xs font-semibold text-[#6fdeb1]">
                  <Icon name="check" className="size-3.5" />
                  <span>Rendered · 1080×1920 MP4 ready to download or share</span>
                </div>
                <p className="text-sm text-[#adb2bd]">
                  Your video for <strong className="text-white">&ldquo;{topic}&rdquo;</strong> finished in the{" "}
                  <strong className="text-white">{chosenStyle.name}</strong> template. Download the MP4 directly or jump
                  into the full studio to tweak captions, voice, and brand kits.
                </p>

                <div className="flex flex-wrap gap-3 pt-1">
                  {videoUrl ? (
                    <a
                      href={videoUrl}
                      download={`aividio-${job.id.slice(0, 8)}.mp4`}
                      className="inline-flex h-11 items-center justify-center gap-2 rounded-xl bg-[#9bc8ff] px-5 text-sm font-semibold text-[#111c42] hover:bg-[#c2dcff]"
                    >
                      Download MP4
                    </a>
                  ) : null}
                  <button
                    type="button"
                    onClick={() => void copyShareLink()}
                    className="inline-flex h-11 items-center justify-center gap-2 rounded-xl bg-[#1b1e23] px-5 text-sm font-semibold text-white ring-1 ring-[#667184] hover:bg-[#252932]"
                  >
                    {copied ? "Link copied!" : "Copy share link"}
                  </button>
                  <Link
                    href={job ? `/jobs/${job.id}` : "/"}
                    className="inline-flex h-11 items-center justify-center rounded-xl px-4 text-sm font-medium text-[#adb2bd] hover:bg-[#1b1e23] hover:text-white"
                  >
                    Open in Studio →
                  </Link>
                </div>

                <div className="border-t border-[#2a2e36] pt-4">
                  <button
                    type="button"
                    onClick={() => {
                      setJob(null);
                      setVideoUrl(null);
                      setRenderError(null);
                      setStep(1);
                    }}
                    className="text-xs font-medium text-[#9bc8ff] underline underline-offset-4 hover:text-[#c2dcff]"
                  >
                    Make another sample short
                  </button>
                </div>
              </div>
            </div>
          )}
        </section>
      ) : null}
    </div>
  );
}
