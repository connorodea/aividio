import { cookies } from "next/headers";
import Link from "next/link";
import { KEY_COOKIE, SESSION_COOKIE, api, apiUrl } from "@/lib/api";
import { LogoMark } from "../components/Logo";
import { ThemeToggle } from "../components/ThemeToggle";
import { PageHeader, button } from "../components/ui";
import { PricingClient, type BillingPlan, type BillingStatusInfo } from "./PricingClient";

export const dynamic = "force-dynamic";
export const metadata = { title: "Pricing" };

async function loadPlans(): Promise<BillingPlan[]> {
  try {
    const res = await fetch(apiUrl("/v1/billing/plans"), { cache: "no-store" });
    if (!res.ok) return [];
    const data = await res.json();
    return Array.isArray(data) ? (data as BillingPlan[]) : [];
  } catch {
    return [];
  }
}

async function loadStatus(): Promise<BillingStatusInfo | null> {
  try {
    const res = await api("/v1/billing/status");
    if (!res.ok) return null;
    const data = (await res.json()) as Partial<BillingStatusInfo>;
    if (typeof data.plan !== "string" || typeof data.status !== "string") return null;
    return {
      plan: data.plan,
      status: data.status,
      active: data.active === true,
      has_billing_account: data.has_billing_account === true,
    };
  } catch {
    return null;
  }
}

export default async function PricingPage() {
  const jar = await cookies();
  const signedIn = Boolean(jar.get(KEY_COOKIE)?.value || jar.get(SESSION_COOKIE)?.value);
  const [plans, billing] = await Promise.all([loadPlans(), signedIn ? loadStatus() : Promise.resolve(null)]);

  return (
    <div className="min-h-dvh bg-canvas px-4 py-6 sm:px-8">
      <div className="mx-auto max-w-4xl space-y-8">
        <header className="flex items-center justify-between gap-3 rounded-2xl bg-surface px-5 py-3 ring-1 ring-line">
          <Link href="/" className="flex items-center gap-2.5 font-display text-sm font-semibold tracking-tight">
            <LogoMark className="size-7" />
            Video Studio
          </Link>
          <div className="flex items-center gap-2">
            {signedIn ? (
              <form action="/logout" method="post">
                <button type="submit" className={button.ghost}>
                  Log out
                </button>
              </form>
            ) : (
              <>
                <Link href="/login" className={button.ghost}>
                  Sign in
                </Link>
                <Link href="/signup" className={button.secondary}>
                  Sign up
                </Link>
              </>
            )}
            <ThemeToggle />
          </div>
        </header>

        <PageHeader
          title="Choose a plan"
          description="Plans are billed via Stripe. Your workspace activates automatically once checkout completes."
        />

        <PricingClient plans={plans} billing={billing} signedIn={signedIn} />
      </div>
    </div>
  );
}
