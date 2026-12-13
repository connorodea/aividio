"use client";

import Link from "next/link";
import { useState } from "react";
import { Icon } from "../components/Icon";
import { Notice, button, card } from "../components/ui";

export interface BillingPlan {
  id: string;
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
  };
}

export interface BillingStatusInfo {
  plan: string;
  status: string;
  active: boolean;
  has_billing_account: boolean;
}

function fmtMinutes(seconds: number): string {
  const mins = Math.round(seconds / 60);
  return `${mins.toLocaleString()} min`;
}

export function PricingClient({
  plans,
  billing,
  signedIn,
}: {
  plans: BillingPlan[];
  billing: BillingStatusInfo | null;
  signedIn: boolean;
}) {
  const [busyPlan, setBusyPlan] = useState<string | null>(null);
  const [busyPortal, setBusyPortal] = useState(false);
  const [error, setError] = useState<string | null>(null);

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
        setError(typeof body.error === "string" ? body.error : "could not start checkout");
        return;
      }
      if (typeof body.url === "string" && body.url) {
        window.location.assign(body.url);
        return;
      }
      setError("Checkout URL missing from server response");
    } catch {
      setError("API unreachable");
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
        setError(typeof body.error === "string" ? body.error : "could not open billing portal");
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
    <div className="space-y-6">
      {billing && !billing.active ? (
        <Notice
          tone={billing.status === "past_due" ? "warn" : "info"}
          title={
            billing.status === "pending_payment"
              ? "Activate your workspace"
              : billing.status === "past_due"
                ? "Payment past due"
                : "Subscription cancelled"
          }
        >
          {billing.status === "pending_payment"
            ? "Choose a subscription plan below to start generating and editing videos."
            : billing.status === "past_due"
              ? "Your latest invoice failed. Update your payment method or subscribe below to restore access."
              : "Your subscription is no longer active. Pick a plan below to reactivate your workspace."}
        </Notice>
      ) : null}

      {billing?.active ? (
        <Notice tone="success" title={`Active plan: ${billing.plan}`}>
          Your workspace is active.{" "}
          <Link href="/" className="font-medium underline underline-offset-4">
            Open Video Studio
          </Link>
        </Notice>
      ) : null}

      {error ? (
        <Notice tone="danger" title="Billing error">
          {error}
        </Notice>
      ) : null}

      <div className="grid gap-5 md:grid-cols-2">
        {plans.map((plan) => {
          const isCurrent = Boolean(billing?.active && billing.plan === plan.id);
          return (
            <section key={plan.id} className={`${card} flex flex-col justify-between p-6`}>
              <div className="space-y-4">
                <div className="flex items-baseline justify-between gap-2">
                  <h2 className="font-display text-xl font-semibold">{plan.name}</h2>
                  {plan.price_display ? (
                    <p className="font-display text-2xl font-semibold">
                      {plan.price_display}
                      <span className="text-sm font-normal text-muted">/{plan.interval}</span>
                    </p>
                  ) : (
                    <p className="text-sm text-muted">Billed {plan.interval}ly via Stripe</p>
                  )}
                </div>
                {plan.description ? <p className="text-sm text-muted">{plan.description}</p> : null}
                <ul className="space-y-2 border-t border-line pt-4 text-sm">
                  <li className="flex items-center gap-2">
                    <Icon name="check" className="size-4 text-success" />
                    <span>{fmtMinutes(plan.limits.monthly_render_seconds)} monthly rendered video</span>
                  </li>
                  <li className="flex items-center gap-2">
                    <Icon name="check" className="size-4 text-success" />
                    <span>Up to {plan.limits.max_concurrent_jobs} concurrent jobs</span>
                  </li>
                  <li className="flex items-center gap-2">
                    <Icon name="check" className="size-4 text-success" />
                    <span>Videos up to {fmtMinutes(plan.limits.max_video_seconds)}</span>
                  </li>
                  <li className="flex items-center gap-2">
                    <Icon name="check" className="size-4 text-success" />
                    <span>Full web dashboard, CLI, and API access</span>
                  </li>
                </ul>
              </div>

              <div className="mt-6 pt-2">
                {!signedIn ? (
                  <Link href="/signup" className={`${button.primary} w-full`}>
                    Sign up for {plan.name}
                  </Link>
                ) : isCurrent ? (
                  <Link href="/" className={`${button.secondary} w-full`}>
                    Current plan — open studio
                  </Link>
                ) : (
                  <button
                    type="button"
                    disabled={busyPlan !== null || !plan.checkout_enabled}
                    onClick={() => startCheckout(plan.id)}
                    className={`${button.primary} w-full`}
                  >
                    {busyPlan === plan.id
                      ? "Redirecting to Stripe…"
                      : !plan.checkout_enabled
                        ? "Stripe billing not configured"
                        : `Subscribe to ${plan.name}`}
                  </button>
                )}
              </div>
            </section>
          );
        })}
      </div>

      {billing?.has_billing_account ? (
        <div className="flex items-center justify-between rounded-xl bg-surface px-5 py-4 ring-1 ring-line">
          <div className="text-sm">
            <p className="font-semibold">Already have a Stripe billing profile?</p>
            <p className="text-muted">Update your card, download invoices, or manage your subscription.</p>
          </div>
          <button type="button" disabled={busyPortal} onClick={openPortal} className={button.secondary}>
            {busyPortal ? "Opening…" : "Manage billing"}
          </button>
        </div>
      ) : null}
    </div>
  );
}
