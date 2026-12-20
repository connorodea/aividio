"use client";

import Link from "next/link";
import { Suspense, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import { AuthFrame } from "../../components/AuthFrame";
import { Icon } from "../../components/Icon";
import { button } from "../../components/ui";

function BillingSuccessInner() {
  const params = useSearchParams();
  const checkoutId = (params.get("checkout_id") ?? "").trim();
  const [state, setState] = useState<"checking" | "active" | "pending">("checking");
  const [plan, setPlan] = useState<string | null>(null);

  useEffect(() => {
    if (checkoutId) {
      window.location.replace(`/welcome?checkout_id=${encodeURIComponent(checkoutId)}`);
      return;
    }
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
          // retry briefly while webhook delivers
        }
        await new Promise((r) => setTimeout(r, 1500));
      }
      if (!cancelled) setState("pending");
    }
    void poll();
    return () => {
      cancelled = true;
    };
  }, [checkoutId]);

  return (
    <div className="w-full max-w-sm space-y-5">
      <div className="flex items-center gap-3">
        <span className="grid size-10 place-items-center rounded-xl bg-success-soft text-success">
          <Icon name="check" className="size-5" />
        </span>
        <h1 className="font-display text-2xl font-semibold tracking-tight">
          {state === "active" ? "You're in" : "Payment received"}
        </h1>
      </div>
      <p className="text-[15px] text-muted">
        {state === "active"
          ? `Your ${plan ?? "paid"} plan is active. Launch the guided first run or jump straight into AIVIDIO.`
          : state === "checking"
            ? "Confirming your AIVIDIO plan…"
            : "Your checkout completed. Billing confirmation may take a few seconds."}
      </p>
      <div className="flex flex-col gap-2">
        <Link href="/welcome" className={`${button.primary} w-full`}>
          Start your first short
        </Link>
        <Link href="/" className={`${button.secondary} w-full`}>
          Open AIVIDIO Studio
        </Link>
      </div>
    </div>
  );
}

export default function BillingSuccessPage() {
  return (
    <AuthFrame>
      <Suspense fallback={<p className="text-sm text-muted">Confirming your AIVIDIO plan…</p>}>
        <BillingSuccessInner />
      </Suspense>
    </AuthFrame>
  );
}
