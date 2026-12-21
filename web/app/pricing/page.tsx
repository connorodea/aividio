import { cookies } from "next/headers";
import Link from "next/link";
import { KEY_COOKIE, SESSION_COOKIE, api, apiUrl } from "@/lib/api";
import { LogoMark } from "../components/Logo";
import { PricingClient, type BillingPlan, type BillingStatusInfo } from "./PricingClient";

export const dynamic = "force-dynamic";
export const metadata = {
  title: "AIVIDIO — Automated Short-Form Video Studio",
  description: "Turn any idea into a narrated, word-captioned 9:16 short in under two minutes.",
};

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
      provider: typeof data.provider === "string" ? data.provider : "polar",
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
    <div className="dark min-h-dvh bg-[#0b0c0e] text-[#f3f4f6]">
      <header className="sticky top-0 z-30 border-b border-[#2a2e36]/80 bg-[#0b0c0e]/90 backdrop-blur-md">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-4 py-3.5 sm:px-8">
          <Link
            href="/pricing"
            className="flex items-center gap-2.5 rounded-lg font-display text-sm font-semibold tracking-tight text-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#a0b5ff]"
          >
            <LogoMark onDark className="size-7" />
            <span>AIVIDIO</span>
          </Link>

          <nav aria-label="Primary" className="hidden items-center gap-6 text-sm text-[#adb2bd] md:flex">
            <a href="#how-it-works" className="transition-colors hover:text-white">
              How it works
            </a>
            <a href="#features" className="transition-colors hover:text-white">
              Features
            </a>
            <a href="#plans" className="transition-colors hover:text-white">
              Pricing
            </a>
          </nav>

          <div className="flex items-center gap-2">
            {signedIn ? (
              <>
                {billing?.active ? (
                  <Link
                    href="/"
                    className="inline-flex h-9 items-center justify-center rounded-lg bg-[#1b1e23] px-3.5 text-sm font-medium text-white ring-1 ring-[#2a2e36] transition-colors hover:bg-[#252932]"
                  >
                    Open studio
                  </Link>
                ) : null}
                <form action="/logout" method="post">
                  <button
                    type="submit"
                    className="inline-flex h-9 items-center justify-center rounded-lg px-3 text-sm font-medium text-[#adb2bd] transition-colors hover:bg-[#1b1e23] hover:text-white"
                  >
                    Log out
                  </button>
                </form>
              </>
            ) : (
              <Link
                href="/login"
                className="inline-flex h-9 items-center justify-center rounded-lg px-3.5 text-sm font-medium text-[#adb2bd] ring-1 ring-[#2a2e36] transition-colors hover:bg-[#1b1e23] hover:text-white"
              >
                Sign in
              </Link>
            )}
          </div>
        </div>
      </header>

      <main>
        <PricingClient plans={plans} billing={billing} />
      </main>

      <footer className="border-t border-[#2a2e36] px-4 py-10 text-sm text-[#9299a7] sm:px-8">
        <div className="mx-auto flex max-w-6xl flex-col items-start justify-between gap-4 sm:flex-row sm:items-center">
          <div className="flex items-center gap-2.5 text-[#f3f4f6]">
            <LogoMark onDark className="size-6" />
            <span className="font-display font-semibold tracking-tight">AIVIDIO</span>
          </div>
          <p>Merchant of record checkout powered by Polar. Passwordless magic-link access included.</p>
          <div className="flex items-center gap-4">
            <Link href="/login" className="hover:text-white">
              Magic sign-in
            </Link>
            <Link href="/help" className="hover:text-white">
              Help
            </Link>
          </div>
        </div>
      </footer>
    </div>
  );
}
