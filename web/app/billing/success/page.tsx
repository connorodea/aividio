"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { AuthFrame } from "../../components/AuthFrame";
import { Icon } from "../../components/Icon";
import { button } from "../../components/ui";

export default function BillingSuccessPage() {
  const [state, setState] = useState<"checking" | "active" | "pending">("checking");
  const [plan, setPlan] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function poll() {
      for (let attempt = 0; attempt < 8 && !cancelled; attempt++) {
        try {
          const res = await fetch("/api/billing/status", { cache: "no-store" });
          if (res.ok) {
            const body = (await res.json()) as { active?: boolean; plan?: string };
            if (body.active) {
              if (!cancelled) {
                setPlan(typeof body.plan === "string" ? body.plan : null);
                setState("active");
              }
              return;
            }
          }
        } catch {
          // retry briefly while Stripe webhook delivers
        }
        await new Promise((r) => setTimeout(r, 1500));
      }
      if (!cancelled) setState("pending");
    }
    void poll();
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <AuthFrame>
      <div className="w-full max-w-sm space-y-5">
        <div className="flex items-center gap-3">
          <span className="grid size-10 place-items-center rounded-xl bg-success-soft text-success">
            <Icon name="check" className="size-5" />
          </span>
          <h1 className="font-display text-2xl font-semibold tracking-tight">
            {state === "active" ? "Subscription active" : "Payment received"}
          </h1>
        </div>
        <p className="text-[15px] text-muted">
          {state === "active"
            ? `Your ${plan ?? "paid"} plan is active. You can now use Video Studio in the browser and CLI.`
            : state === "checking"
              ? "Confirming your subscription with Stripe…"
              : "Your checkout completed. Stripe may take a few seconds to confirm your subscription."}
        </p>
        <div className="flex flex-col gap-2">
          <Link href="/" className={`${button.primary} w-full`}>
            Open Video Studio
          </Link>
          <Link href="/pricing" className={`${button.secondary} w-full`}>
            View billing status
          </Link>
        </div>
      </div>
    </AuthFrame>
  );
}
