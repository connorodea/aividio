"use client";

import Link from "next/link";
import { useState } from "react";
import { Icon } from "../components/Icon";
import { TemplateFrame } from "../components/TemplateFrame";

export interface BillingPlan {
  id: string;
  provider?: string;
  name: string;
  description: string;
  price_display: string | null;
  interval: string;
  checkout_enabled: boolean;
  limits: {
    monthly_render_seconds: number;
    max_concurrent_jobs: number;
    max_video_seconds: number;
    max_upload_bytes: number;
    max_upload_seconds: number;
    max_export_resolution?: string;
  };
}

export interface BillingStatusInfo {
  plan: string;
  status: string;
  active: boolean;
  has_billing_account: boolean;
  provider?: string;
}

const CAPABILITY_CHIPS = [
  "9:16 vertical shorts",
  "Word-synced captions",
  "Natural AI narration",
  "Stock & AI visuals",
  "Brand kits & presets",
  "CLI & HTTP API",
];

const HERO_FRAMES = [
  {
    id: "bold",
    label: "Bold Hook",
    text: "3 habits that double output",
    style: {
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
    label: "Editorial",
    text: "How tides follow the moon",
    style: {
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
    label: "Minimal",
    text: "Ship shorts on autopilot",
    style: {
      font_size: 62,
      text_color: "#9BC8FF",
      stroke_color: "#0B0C0E",
      stroke_width: 5,
      box_color: "#0B0C0EB8",
      max_width_ratio: 0.88,
      y_ratio: 0.74,
    },
  },
];

const HOW_IT_WORKS = [
  {
    step: "01",
    title: "Describe your video",
    body: "Drop in a topic, rough notes, or a finished script. AIVIDIO structures the hook, beats, and pacing automatically.",
  },
  {
    step: "02",
    title: "Pick a look & voice",
    body: "Choose from crisp 9:16 caption templates, visual treatments, and narration voices — or apply your saved brand kit.",
  },
  {
    step: "03",
    title: "Render & ship",
    body: "Export a ready-to-post 1080×1920 or 4K MP4 in under two minutes from the browser, CLI, or automated agent workflow.",
  },
];

const FEATURES = [
  {
    eyebrow: "Captions that hold attention",
    headline: "Word-accurate captions, so viewers stay past the first three seconds.",
    body: "Every syllable is timed directly to your voiceover and rendered into the video with readable contrast, safe margins, and custom brand fonts.",
    tag: "Auto-timed SRT + burned-in styles",
  },
  {
    eyebrow: "Zero timeline scrubbing",
    headline: "Built-in narration and pacing, so you never open a heavy video editor.",
    body: "Skip juggling script docs, voice apps, B-roll folders, and caption plugins. One run generates audio, cuts scenes to the beat, and masters loudness.",
    tag: "Voiceover + scene cuts in one pass",
  },
  {
    eyebrow: "Built for teams and agents",
    headline: "CLI and HTTP API native, so both creators and AI agents ship on schedule.",
    body: "Everything you can click in the studio works identically from scripts, cron jobs, and autonomous coding agents with per-tenant quotas and webhooks.",
    tag: "Browser studio + video-studio CLI",
  },
  {
    eyebrow: "Predictable production",
    headline: "Spend caps and brand guardrails, so every export stays on-brand and on-budget.",
    body: "Lock colors, fonts, resolution ceilings, and draft-safe defaults so your team can produce daily shorts without surprise provider bills.",
    tag: "Draft-safe defaults + quota controls",
  },
];

type Testimonial = { quote: string; author: string; role: string };

// Real, permission-granted customer quotes only, supplied by the owner as JSON in NEXT_PUBLIC_TESTIMONIALS_JSON.
// Never ship invented quotes: with no real quotes configured, the section is not rendered.
const TESTIMONIALS: Testimonial[] = (() => {
  try {
    const raw = JSON.parse(process.env.NEXT_PUBLIC_TESTIMONIALS_JSON || "[]");
    return Array.isArray(raw)
      ? raw.filter((t): t is Testimonial => !!t && typeof t.quote === "string" && typeof t.author === "string")
      : [];
  } catch {
    return [];
  }
})();

function fmtMinutes(seconds: number): string {
  const mins = Math.round(seconds / 60);
  return `${mins.toLocaleString()} min`;
}

function planNote(plan: BillingPlan | undefined): string {
  if (!plan) return "Instant passwordless access · Powered by Polar";
  const intervalLabel =
    plan.interval === "one_time"
      ? "One-time purchase"
      : plan.interval === "year"
        ? "Annual plan · Cancel anytime"
        : "Monthly plan · Cancel anytime";
  return `${intervalLabel} · No account form before checkout · Instant access`;
}

function ctaLabel(plan: BillingPlan | undefined, busy: boolean): string {
  if (busy) return "Redirecting to Polar checkout…";
  if (!plan) return "Get AIVIDIO";
  if (plan.price_display) {
    const suffix = plan.interval === "month" ? "/mo" : plan.interval === "year" ? "/yr" : "";
    return `Get AIVIDIO – ${plan.price_display}${suffix}`;
  }
  return `Get AIVIDIO ${plan.name}`;
}

export function PricingClient({
  plans,
  billing,
}: {
  plans: BillingPlan[];
  billing: BillingStatusInfo | null;
}) {
  const defaultPlan = plans.find((p) => p.id === "pro") ?? plans[0];
  const [selectedPlanId, setSelectedPlanId] = useState<string>(defaultPlan?.id ?? "pro");
  const [busyPlan, setBusyPlan] = useState<string | null>(null);
  const [busyPortal, setBusyPortal] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const activePlan = plans.find((p) => p.id === selectedPlanId) ?? defaultPlan;

  async function startCheckout(planId: string) {
    setBusyPlan(planId);
    setError(null);
    try {
      const res = await fetch("/api/billing/checkout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ plan: planId }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "Could not start checkout");
        return;
      }
      if (typeof body.url === "string" && body.url) {
        window.location.assign(body.url);
        return;
      }
      setError("Checkout URL missing from server response");
    } catch {
      setError("API unreachable — check that the AIVIDIO API is running");
    } finally {
      setBusyPlan(null);
    }
  }

  async function openPortal() {
    setBusyPortal(true);
    setError(null);
    try {
      const res = await fetch("/api/billing/portal", { method: "POST" });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "Could not open billing portal");
        return;
      }
      if (typeof body.url === "string" && body.url) {
        window.location.assign(body.url);
      }
    } catch {
      setError("API unreachable");
    } finally {
      setBusyPortal(false);
    }
  }

  return (
    <div className="space-y-24 pb-24">
      {/* Status banners for returning signed-in users */}
      {(billing || error) ? (
        <div className="mx-auto max-w-6xl px-4 pt-6 sm:px-8">
          <div className="space-y-3">
            {billing?.active ? (
              <div
                role="status"
                className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#6fdeb1]/30 bg-[#123327] px-4 py-3 text-sm text-[#6fdeb1]"
              >
                <div className="flex items-center gap-2.5">
                  <Icon name="check" className="size-4 shrink-0" />
                  <span>
                    Active plan: <strong className="capitalize text-white">{billing.plan}</strong>. Your AIVIDIO studio
                    is ready.
                  </span>
                </div>
                <div className="flex items-center gap-3">
                  <Link href="/" className="font-semibold text-white underline underline-offset-4">
                    Open studio
                  </Link>
                  {billing.has_billing_account ? (
                    <button
                      type="button"
                      disabled={busyPortal}
                      onClick={openPortal}
                      className="rounded-lg bg-white/10 px-3 py-1.5 text-xs font-medium text-white hover:bg-white/20"
                    >
                      {busyPortal ? "Opening…" : "Manage billing"}
                    </button>
                  ) : null}
                </div>
              </div>
            ) : billing && !billing.active ? (
              <div
                role="status"
                className="flex items-center gap-2.5 rounded-xl border border-[#f4c47b]/30 bg-[#3a2b19] px-4 py-3 text-sm text-[#f4c47b]"
              >
                <Icon name="alert" className="size-4 shrink-0" />
                <span>
                  {billing.status === "past_due"
                    ? "Your latest payment needs attention. Renew below or update your card in the billing portal."
                    : "Choose a plan below to activate your workspace instantly."}
                </span>
              </div>
            ) : null}

            {error ? (
              <div
                role="alert"
                className="flex items-center gap-2.5 rounded-xl border border-[#ff8891]/35 bg-[#3c1d24] px-4 py-3 text-sm text-[#ff8891]"
              >
                <Icon name="alert" className="size-4 shrink-0" />
                <span className="font-medium">{error}</span>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}

      {/* Hero: dark, product-first, ONE primary CTA with live price */}
      <section aria-labelledby="hero-heading" className="mx-auto max-w-6xl px-4 pt-12 sm:px-8 sm:pt-20">
        <div className="mx-auto max-w-3xl text-center">
          <div className="inline-flex items-center gap-2 rounded-full border border-[#2a2e36] bg-[#14161a] px-3.5 py-1.5 text-xs font-medium text-[#adb2bd]">
            <span aria-hidden className="size-2 rounded-full bg-[#6fdeb1]" />
            <span>No account form before checkout · Passwordless access</span>
          </div>

          <h1
            id="hero-heading"
            className="mt-6 font-display text-[clamp(2.5rem,6vw,4.5rem)] font-semibold leading-[1.03] tracking-[-0.04em] text-white"
          >
            Turn one idea into a posted short.
          </h1>

          <p className="mx-auto mt-5 max-w-2xl text-base leading-relaxed text-[#adb2bd] sm:text-lg">
            AIVIDIO scripts, narrates, captions, and renders crisp 9:16 videos automatically — from a prompt or one CLI
            command.
          </p>

          {/* Single primary CTA with live price */}
          <div className="mt-8 flex flex-col items-center gap-3">
            <button
              type="button"
              data-testid="hero-primary-cta"
              disabled={busyPlan !== null || (activePlan !== undefined && !activePlan.checkout_enabled)}
              onClick={() => startCheckout(activePlan?.id ?? "pro")}
              className="inline-flex h-13 min-w-[260px] items-center justify-center gap-2 rounded-xl bg-[#9bc8ff] px-7 text-base font-semibold text-[#111c42] shadow-[0_12px_40px_-10px_rgba(155,200,255,0.45)] transition-all hover:bg-[#c2dcff] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#a0b5ff] disabled:cursor-not-allowed disabled:opacity-50"
            >
              <span>{ctaLabel(activePlan, busyPlan === (activePlan?.id ?? "pro"))}</span>
              <span aria-hidden>→</span>
            </button>

            <p className="text-xs text-[#9299a7]">{planNote(activePlan)}</p>

            {activePlan && !activePlan.checkout_enabled ? (
              <p className="text-xs text-[#f4c47b]">
                Polar sandbox token &amp; product IDs not configured on this server yet — see docs/BILLING.md.
              </p>
            ) : null}
          </div>

          {/* Capability chips */}
          <ul
            aria-label="Core capabilities"
            className="mt-8 flex flex-wrap items-center justify-center gap-2"
          >
            {CAPABILITY_CHIPS.map((chip) => (
              <li
                key={chip}
                className="rounded-full border border-[#2a2e36] bg-[#14161a] px-3 py-1 text-xs font-medium text-[#d5d9e2]"
              >
                {chip}
              </li>
            ))}
          </ul>
        </div>

        {/* Product-first visual stage */}
        <div className="mt-12 rounded-3xl border border-[#2a2e36] bg-gradient-to-b from-[#14161a] to-[#0e1014] p-4 shadow-[0_32px_90px_-30px_rgba(0,0,0,0.85)] sm:p-7">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[#2a2e36] pb-4 text-xs text-[#9299a7]">
            <div className="flex items-center gap-2">
              <span aria-hidden className="size-2.5 rounded-full bg-[#2a2e36]" />
              <span aria-hidden className="size-2.5 rounded-full bg-[#2a2e36]" />
              <span aria-hidden className="size-2.5 rounded-full bg-[#2a2e36]" />
              <span className="ml-2 font-mono text-[#d5d9e2]">aividio studio · 1080×1920 vertical render</span>
            </div>
            <span className="inline-flex items-center gap-1.5 rounded-full bg-[#123327] px-2.5 py-0.5 font-medium text-[#6fdeb1]">
              <span aria-hidden className="size-1.5 rounded-full bg-current" />
              Ready in under 2 min
            </span>
          </div>

          <div className="mt-6 grid grid-cols-1 gap-4 sm:grid-cols-3">
            {HERO_FRAMES.map((frame) => (
              <div
                key={frame.id}
                className="rounded-2xl border border-[#2a2e36] bg-[#101216] p-3"
              >
                <TemplateFrame
                  templateId={frame.id}
                  style={frame.style}
                  text={frame.text}
                  className="ring-1 ring-white/10"
                />
                <div className="mt-3 flex items-center justify-between text-xs">
                  <span className="font-medium text-white">{frame.label}</span>
                  <span className="font-mono text-[#9299a7]">9:16 · MP4</span>
                </div>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* The problem / The old ways / Or just use AIVIDIO */}
      <section aria-labelledby="contrast-heading" className="mx-auto max-w-6xl px-4 sm:px-8">
        <div className="mx-auto max-w-2xl text-center">
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-[#9bc8ff]">Why switch</p>
          <h2 id="contrast-heading" className="mt-3 font-display text-3xl font-semibold tracking-tight text-white sm:text-4xl">
            Short-form video shouldn&apos;t take five apps and an afternoon.
          </h2>
        </div>

        <div className="mt-10 grid gap-5 lg:grid-cols-3">
          <article className="rounded-2xl border border-[#2a2e36] bg-[#14161a] p-6">
            <p className="text-xs font-semibold uppercase tracking-[0.14em] text-[#ff8891]">The problem</p>
            <h3 className="mt-2 font-display text-xl font-semibold text-white">
              Great ideas die in the editing queue
            </h3>
            <p className="mt-3 text-sm leading-relaxed text-[#adb2bd]">
              You already know what to say. Yet turning a single 45-second insight into a narrated, captioned vertical
              clip stalls every week because the production tax is too high.
            </p>
          </article>

          <article className="rounded-2xl border border-[#2a2e36] bg-[#14161a] p-6">
            <p className="text-xs font-semibold uppercase tracking-[0.14em] text-[#f4c47b]">The old ways</p>
            <h3 className="mt-2 font-display text-xl font-semibold text-white">
              Glue together 5 brittle tools by hand
            </h3>
            <ul className="mt-3 space-y-2 text-sm text-[#adb2bd]">
              <li>• Write in a doc, paste into a voice generator</li>
              <li>• Hunt stock clips, crop to 9:16, align keyframes</li>
              <li>• Fix broken auto-captions and re-export three times</li>
            </ul>
          </article>

          <article className="rounded-2xl border border-[#9bc8ff]/40 bg-gradient-to-b from-[#172544] to-[#14161a] p-6">
            <p className="text-xs font-semibold uppercase tracking-[0.14em] text-[#6fdeb1]">Or just use AIVIDIO</p>
            <h3 className="mt-2 font-display text-xl font-semibold text-white">
              One prompt in, finished 9:16 MP4 out
            </h3>
            <p className="mt-3 text-sm leading-relaxed text-[#d5d9e2]">
              Pay once via Polar, land straight in the studio with zero password setup, and render your first narrated,
              word-captioned short in under two minutes.
            </p>
          </article>
        </div>
      </section>

      {/* 3-step How it works */}
      <section id="how-it-works" aria-labelledby="how-heading" className="mx-auto max-w-6xl px-4 sm:px-8">
        <div className="mx-auto max-w-2xl text-center">
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-[#9bc8ff]">How it works</p>
          <h2 id="how-heading" className="mt-3 font-display text-3xl font-semibold tracking-tight text-white sm:text-4xl">
            From idea to downloadable MP4 in three steps.
          </h2>
        </div>

        <ol className="mt-10 grid gap-5 md:grid-cols-3">
          {HOW_IT_WORKS.map((item) => (
            <li
              key={item.step}
              className="rounded-2xl border border-[#2a2e36] bg-[#14161a] p-6"
            >
              <span className="inline-flex rounded-lg bg-[#1b1e23] px-2.5 py-1 font-mono text-xs font-semibold text-[#9bc8ff] ring-1 ring-[#2a2e36]">
                STEP {item.step}
              </span>
              <h3 className="mt-4 font-display text-xl font-semibold text-white">{item.title}</h3>
              <p className="mt-2.5 text-sm leading-relaxed text-[#adb2bd]">{item.body}</p>
            </li>
          ))}
        </ol>
      </section>

      {/* Feature sections: short "X, so Y" headlines */}
      <section id="features" aria-labelledby="features-heading" className="mx-auto max-w-6xl px-4 sm:px-8">
        <div className="mx-auto max-w-2xl text-center">
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-[#9bc8ff]">Built for velocity</p>
          <h2 id="features-heading" className="mt-3 font-display text-3xl font-semibold tracking-tight text-white sm:text-4xl">
            Every step of short-form production, engineered together.
          </h2>
        </div>

        <div className="mt-10 grid gap-5 md:grid-cols-2">
          {FEATURES.map((feat) => (
            <article
              key={feat.headline}
              className="flex flex-col justify-between rounded-2xl border border-[#2a2e36] bg-[#14161a] p-7"
            >
              <div>
                <p className="text-xs font-semibold uppercase tracking-[0.14em] text-[#9299a7]">{feat.eyebrow}</p>
                <h3 className="mt-2.5 font-display text-2xl font-semibold leading-snug tracking-tight text-white">
                  {feat.headline}
                </h3>
                <p className="mt-3 text-sm leading-relaxed text-[#adb2bd]">{feat.body}</p>
              </div>
              <div className="mt-6 pt-4 border-t border-[#2a2e36]">
                <span className="inline-flex items-center gap-2 text-xs font-medium text-[#9bc8ff]">
                  <Icon name="check" className="size-3.5" />
                  {feat.tag}
                </span>
              </div>
            </article>
          ))}
        </div>
      </section>

      {/* Testimonials: only real, owner-supplied quotes */}
      {TESTIMONIALS.length > 0 ? (
      <section aria-labelledby="testimonials-heading" className="mx-auto max-w-6xl px-4 sm:px-8">
        <div className="mx-auto max-w-2xl text-center">
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-[#9bc8ff]">Creators shipping daily</p>
          <h2 id="testimonials-heading" className="mt-3 font-display text-3xl font-semibold tracking-tight text-white sm:text-4xl">
            Less timeline wrestling. More published shorts.
          </h2>
        </div>

        <div className="mt-10 grid gap-5 md:grid-cols-3">
          {TESTIMONIALS.map((t) => (
            <figure
              key={t.author}
              className="flex flex-col justify-between rounded-2xl border border-[#2a2e36] bg-[#14161a] p-6"
            >
              <blockquote className="text-sm leading-relaxed text-[#e4e7ee]">
                &ldquo;{t.quote}&rdquo;
              </blockquote>
              <figcaption className="mt-5 border-t border-[#2a2e36] pt-4 text-xs">
                <p className="font-semibold text-white">{t.author}</p>
                <p className="text-[#9299a7]">{t.role}</p>
              </figcaption>
            </figure>
          ))}
        </div>
      </section>
      ) : null}

      {/* Plan selection & repeated primary CTA */}
      <section id="plans" aria-labelledby="plans-heading" className="mx-auto max-w-5xl px-4 sm:px-8">
        <div className="rounded-3xl border border-[#2a2e36] bg-gradient-to-b from-[#14161a] to-[#101216] p-6 sm:p-10">
          <div className="mx-auto max-w-2xl text-center">
            <p className="text-xs font-semibold uppercase tracking-[0.16em] text-[#9bc8ff]">Simple pricing</p>
            <h2 id="plans-heading" className="mt-2 font-display text-3xl font-semibold tracking-tight text-white sm:text-4xl">
              Start creating in 60 seconds.
            </h2>
            <p className="mt-3 text-sm text-[#adb2bd]">
              No account form before paying. Checkout on Polar, land straight in AIVIDIO, and render your first short.
            </p>
          </div>

          {plans.length > 0 ? (
            <div className="mt-8 grid gap-5 md:grid-cols-2">
              {plans.map((plan) => {
                const isSelected = selectedPlanId === plan.id;
                const isCurrent = Boolean(billing?.active && billing.plan === plan.id);
                return (
                  <div
                    key={plan.id}
                    className={`flex flex-col justify-between rounded-2xl border p-6 transition-colors ${
                      isSelected
                        ? "border-[#9bc8ff] bg-[#171c26]"
                        : "border-[#2a2e36] bg-[#14161a] hover:border-[#667184]"
                    }`}
                  >
                    <div className="space-y-4">
                      <div className="flex items-baseline justify-between gap-2">
                        <h3 className="font-display text-xl font-semibold text-white">{plan.name}</h3>
                        {plan.price_display ? (
                          <p className="font-display text-2xl font-semibold text-white tabular">
                            {plan.price_display}
                            {plan.interval !== "one_time" ? (
                              <span className="text-sm font-normal text-[#9299a7]">/{plan.interval}</span>
                            ) : null}
                          </p>
                        ) : (
                          <p className="text-xs text-[#9299a7]">Live price from Polar</p>
                        )}
                      </div>
                      {plan.description ? <p className="text-sm text-[#adb2bd]">{plan.description}</p> : null}
                      <ul className="space-y-2 border-t border-[#2a2e36] pt-4 text-sm text-[#d5d9e2]">
                        <li className="flex items-center gap-2">
                          <Icon name="check" className="size-4 text-[#6fdeb1]" />
                          <span>{fmtMinutes(plan.limits.monthly_render_seconds)} rendered video / month</span>
                        </li>
                        <li className="flex items-center gap-2">
                          <Icon name="check" className="size-4 text-[#6fdeb1]" />
                          <span>Up to {plan.limits.max_concurrent_jobs} concurrent renders</span>
                        </li>
                        <li className="flex items-center gap-2">
                          <Icon name="check" className="size-4 text-[#6fdeb1]" />
                          <span>Videos up to {fmtMinutes(plan.limits.max_video_seconds)}</span>
                        </li>
                        <li className="flex items-center gap-2">
                          <Icon name="check" className="size-4 text-[#6fdeb1]" />
                          <span>
                            Up to {plan.limits.max_export_resolution ?? "1080p"} exports · Studio + CLI + API
                          </span>
                        </li>
                      </ul>
                    </div>

                    <div className="mt-6 pt-2">
                      {isCurrent ? (
                        <Link
                          href="/"
                          className="inline-flex h-11 w-full items-center justify-center rounded-xl bg-[#1b1e23] px-4 text-sm font-semibold text-white ring-1 ring-[#6fdeb1]/50 hover:bg-[#252932]"
                        >
                          Current plan — open studio
                        </Link>
                      ) : (
                        <button
                          type="button"
                          disabled={busyPlan !== null || !plan.checkout_enabled}
                          onClick={() => {
                            setSelectedPlanId(plan.id);
                            void startCheckout(plan.id);
                          }}
                          className={`inline-flex h-11 w-full items-center justify-center gap-2 rounded-xl px-4 text-sm font-semibold transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#a0b5ff] disabled:cursor-not-allowed disabled:opacity-50 ${
                            isSelected
                              ? "bg-[#9bc8ff] text-[#111c42] hover:bg-[#c2dcff]"
                              : "bg-[#1b1e23] text-white ring-1 ring-[#667184] hover:bg-[#252932]"
                          }`}
                        >
                          {ctaLabel(plan, busyPlan === plan.id)}
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          ) : null}

          <div className="mt-8 flex flex-col items-center gap-3 border-t border-[#2a2e36] pt-8 text-center">
            <button
              type="button"
              data-testid="footer-primary-cta"
              disabled={busyPlan !== null || (activePlan !== undefined && !activePlan.checkout_enabled)}
              onClick={() => startCheckout(activePlan?.id ?? "pro")}
              className="inline-flex h-12 min-w-[260px] items-center justify-center gap-2 rounded-xl bg-[#9bc8ff] px-7 text-base font-semibold text-[#111c42] transition-colors hover:bg-[#c2dcff] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#a0b5ff] disabled:cursor-not-allowed disabled:opacity-50"
            >
              <span>{ctaLabel(activePlan, busyPlan === (activePlan?.id ?? "pro"))}</span>
              <span aria-hidden>→</span>
            </button>
            <p className="text-xs text-[#9299a7]">{planNote(activePlan)}</p>
          </div>
        </div>
      </section>
    </div>
  );
}
